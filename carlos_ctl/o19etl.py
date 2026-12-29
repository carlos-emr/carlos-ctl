# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""ETL phase of the OSCAR 19 importer (experimental): manifest-driven copy
from the o19_import staging schema into the live CARLOS schema, plus the
o19_archive capture of everything CARLOS no longer models.

Statement GENERATION is pure (unit-tested against golden SQL); EXECUTION
goes through the caller-supplied query callable with a session prelude of
sql_log_bin=0, FOREIGN_KEY_CHECKS=0, sql_mode='NO_AUTO_VALUE_ON_ZERO'. The
copy stays non-strict while preserving explicit zero AUTO_INCREMENT ids.
It is deliberately outside the binlog — the pre/post backups bracket it,
and P0 refused replicas.

Sanitizer policy (migration plan §4.3): zero dates NULL out only where the
target column is nullable; enum values outside the target's set fall to the
column default WITH a report line; over-length values ERROR before any copy
— truncating PHI silently is never acceptable. CARLOS-added NOT NULL
columns without defaults abort with the list of columns needing a
value_exprs curation entry, before anything is written.

Surrogate ids: a merge-class table whose natural key is not its PK gets
fresh AUTO_INCREMENT ids for appended rows. Every such table therefore
records an old->new id map in o19_archive (<table>__idmap), and child
tables declared in the manifest's `fk_remap` read their foreign key
through that map — a clinic-defined lookup list keeps its items.

Everything the manifest does not know is still preserved: staging tables
absent from the manifest are archived whole (unknown-as-archive), and
columns the manifest does not map on known tables are shadow-captured.
"""

import hashlib
import json
import os
import re
import time
from contextlib import nullcontext
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

from . import o19billing, o19chart, o19debug, o19digest, o19forms, o19map_schema, o19_preflight, schema_contract
from .util import sql_escape, warn

# Version 7 requires consent approval before copy and explicit administrative role grants.
# Version 8 copies a manifest's `adaptive` columns into CARLOS's same-named
# columns instead of archiving them, so a copy half-written under 7 would
# finish with the same source column treated two ways.
ETL_CONTRACT_VERSION = 8
PROTECT_CHARSET_RESIDUALS = "protect_charset_residuals"

# a copy is windowed over the id RANGE, so a sparse id space costs
# windows rather than rows. Beyond this the range is not a table's id
# space any more and building the list alone would exhaust memory.
MAX_CHUNK_WINDOWS = 200000


CHUNK_ROWS = 50000


def chunk_span_refusal(table: str, chunk_col: str, lo: int,
                       hi: int) -> Optional[str]:
    """The refusal text when a chunked table's id range is too wide to
    window, or None when it is copyable.

    Called BEFORE the table's first target write (the replace_seed DELETE
    and the ``started`` checkpoint both follow it). The id space comes
    from the dump, so one row with a BIGINT id near the type's ceiling
    asks for ~1.8e14 windows and the process dies of memory exhaustion at
    P4, mid-write, with the OOM killer free to take mariadbd with it.
    Refusing after the DELETE would have destroyed the target's rows and
    contradicted this message's own "nothing has been written" promise.
    """
    span = (hi - lo) // CHUNK_ROWS + 1
    if span <= MAX_CHUNK_WINDOWS:
        return None
    return ("{0}: its {1} column spans {2}..{3}, which needs {4} copy "
            "windows — the id space is far larger than the table. Nothing "
            "has been written for this table, but earlier tables in this "
            "run have been: restore the pre-import snapshot, renumber or "
            "remove the outlying row(s) in the source, re-export, and "
            "start over. (A re-exported dump cannot be offered to this "
            "workspace with --restage once the ETL has copied from the "
            "one staged earlier.)".format(
                table, chunk_col, lo, hi, span))


def absent_table_disposition(table: str, cls: str,
                             tolerated: Sequence[str],
                             in_target: bool) -> Tuple[bool, str]:
    """(clear the target's rows?, the report note) for a manifest table
    this dump does not contain.

    P0 lets a PRISTINE_TOLERATED_TABLES table through the stock-deploy
    gate holding rows (this deploy's own audit trail) ONLY because the
    copy deletes them before the clinic's id-intact rows land. When the
    dump has no such table that copy never runs, so those rows would end
    up interleaved with the clinic's history under CARLOS — hence the
    clear, even though there is nothing to copy in.

    Both the class and the target's own schema are checked because this
    is generic over PRISTINE_TOLERATED_TABLES: an entry of some other
    class would otherwise be emptied below the `cls in (copy, merge)`
    test that decides whether anything is reported at all, destroying
    target rows silently.

    The note is returned whether or not this run is the one that does the
    delete. `absent_tables` is rebuilt from scratch on every run and the
    whole block is re-emitted, so deriving it from "did I just clear it"
    dropped the line on every --resume — taking, out of the shareable
    report, the one fact the P0 tolerance rests on.
    """
    if table in tolerated and cls in ("copy", "merge") and in_target:
        return True, " (absent: the target's own rows were cleared)"
    if table in o19map_schema.SEED_ROW_COUNTS:
        return False, " (seeded: CARLOS defaults stand)"
    return False, ""


def absent_table_plan(table: str, cls: str, tolerated: Sequence[str],
                      in_target: bool,
                      already_cleared: bool) -> Tuple[bool, Optional[str]]:
    """(run the DELETE now?, the report line or None) for a manifest table
    this dump does not carry.

    The ledger gates the DELETE and NOTHING else. `absent_tables` is
    rebuilt from scratch on every run while the ledger remembers across
    them, so conditioning the report line on it drops the line from every
    --resume -- and with it the one fact P0's tolerance rests on. That
    regression shipped once and three source-text guards failed to pin
    it, because it lived at the call site rather than in a function.
    Deciding both here is what makes it testable: the line comes back
    whether or not this run is the one that clears.
    """
    clear, note = absent_table_disposition(table, cls, tolerated, in_target)
    line = "{0}{1}".format(table, note) if cls in ("copy", "merge") else None
    return (clear and not already_cleared), line


REPAIR_TEMPLATE = ("CONVERT(BINARY CONVERT({0} USING latin1) USING utf8mb4)")


def double_encoded_predicate(expr: str) -> str:
    """Row predicate: `expr` holds UTF-8 text that went through a latin1
    hop (mojibake such as 'Ã©' for 'é'). Byte-ALIGNED and lossless by
    construction: the value must round-trip down to latin1 unchanged
    (every character representable), those latin1 bytes must form valid
    UTF-8 (converting them back to bytes loses nothing), and the value
    must contain a non-ASCII character. A substring match on a hex dump
    ('%C383%') is not aligned — it flags '1,800' — and re-encoding a whole
    column corrupts every correctly stored 'é'; hence per-row repair."""
    # normalise to utf8mb4 FIRST: staged O19 tables are usually latin1
    # (the MySQL 5.x default), and BINARY-comparing a latin1 value with
    # its utf8mb4 re-encoding compares different byte strings — which
    # silently marked every mojibake row as clean
    u = "CONVERT({0} USING utf8mb4)".format(expr)
    down = "CONVERT({0} USING latin1)".format(u)
    # "contains a non-ASCII character" as a byte-vs-character length
    # test (the same clause the standalone preflight uses on the old
    # servers, whose Spencer regex engine misreads a \x class)
    return ("{0} IS NOT NULL AND LENGTH({1}) <> CHAR_LENGTH({1}) AND "
            "BINARY CONVERT({2} USING utf8mb4) = BINARY {1} AND "
            "BINARY CONVERT(CONVERT(BINARY {2} USING utf8mb4) USING binary) "
            "= BINARY {2}".format(expr, u, down))


# rows that LOOK double-encoded (an 'Ã'/'Â' lead byte followed by a
# continuation-range character) but fail the lossless predicate: mixed or
# thrice-encoded text the standard repair cannot round-trip (B8)
MOJIBAKE_MARKER_RE = "'[\\\\x{C3}\\\\x{C2}][\\\\x{80}-\\\\x{BF}]'"


# Guard speculative conversions with target-side binary PCRE. Never HEX a
# whole note: HEX doubles its size and can exceed max_allowed_packet even
# when the value itself fits. These guards do not run on the old source DB.
UTF8_BYTE_PATTERN = o19_preflight.UTF8_BYTE_PATTERN
LATIN1_UTF8_BYTE_PATTERN = o19_preflight.LATIN1_UTF8_BYTE_PATTERN


def repair_expr(expr: str, exact: bool = False, protect_charset_residuals: bool = True) -> str:
    """One verified repair path, shared with the assessment."""
    return o19_preflight.validated_charset_repair(expr, exact, protect_charset_residuals)


# --------------------------------------------------------------------------
# introspection
# --------------------------------------------------------------------------

def _generated_extra(extra: str) -> bool:
    """Whether information_schema.COLUMNS.EXTRA describes a generated
    column: `VIRTUAL GENERATED` or `STORED GENERATED` (MariaDB 10.2+,
    MySQL 5.7+), or `VIRTUAL` or `PERSISTENT` (MariaDB 10.0 and 10.1).
    Read word by word, because MySQL 8 reports an expression default
    (`DEFAULT CURRENT_TIMESTAMP`) as `DEFAULT_GENERATED`, a column any
    INSERT writes."""
    return bool({"GENERATED", "VIRTUAL", "PERSISTENT"}
                & set(str(extra or "").upper().split()))


def introspect_columns(query, schema: str) -> Dict[str, Dict[str, dict]]:
    """{table: {column: {type, column_type, nullable, char_len, default,
    extra, primitive}}} from information_schema."""
    out: Dict[str, Dict[str, dict]] = {}
    primitive = {t: set(cols) for t, cols
                 in getattr(o19map_schema, "PRIMITIVE_COLUMNS", {}).items()}
    rows = query(
        "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, "
        "IS_NULLABLE, IFNULL(CHARACTER_MAXIMUM_LENGTH, 0), "
        "IFNULL(COLUMN_DEFAULT, '\\0NONE'), EXTRA, "
        "IFNULL(CHARACTER_OCTET_LENGTH, 0), "
        "IFNULL(CHARACTER_SET_NAME, ''), IFNULL(COLLATION_NAME, '') "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = '{0}' "
        # a VIEW's columns are described here exactly like a table's, and
        # a dump carries the clinic's views: without this a view becomes
        # an "unknown table" the preservation step tries to CREATE TABLE
        # ... LIKE, which is error 1347 mid-P4
        "AND TABLE_NAME IN (SELECT TABLE_NAME FROM "
        "information_schema.TABLES WHERE TABLE_SCHEMA = '{0}' "
        "AND TABLE_TYPE = 'BASE TABLE')"
        .format(schema))
    for r in rows:
        if len(r) < 8:
            continue
        t, c, dtype, ctype, nullable, char_len, default, extra = r[:8]
        octet_len = int(r[8] or 0) if len(r) > 8 else 0
        # NULL for every non-character column (numbers, dates, BLOBs);
        # a query answering fewer columns (the tests' fakes) reads as
        # "not known", which archived_column_type treats the same way
        charset = (r[9] or None) if len(r) > 9 else None
        collation = (r[10] or None) if len(r) > 10 else None
        has_default = default not in ("\\0NONE", "\0NONE")
        # MariaDB quotes string defaults in information_schema ('x'),
        # MySQL does not; a literal NULL default is "no value"
        value: Optional[str] = default if has_default else None
        if value is not None:
            # MariaDB quotes string defaults in information_schema ('x')
            # and escapes inside them; MySQL 5.x reports the bare value.
            # The stored value is the VALUE, so a caller re-emitting it
            # escapes once rather than twice (see unquote_default).
            value = None if value.upper() == "NULL" else unquote_default(value)
        out.setdefault(t, {})[c] = {
            "type": dtype.lower(),
            "column_type": ctype,
            "nullable": nullable.upper() == "YES",
            "char_len": int(char_len or 0),
            # TEXT/BLOB capacity is in BYTES: a same-declared column is
            # not the same capacity once the charset widens, which is
            # exactly the latin1 -> utf8mb4 move this import makes
            "octet_len": octet_len,
            "has_default": has_default,
            "default": value,
            "auto_increment": "auto_increment" in extra.lower(),
            # a generated column takes no written value: the server keeps
            # computing its own and answers an INSERT naming it with
            # warning 1906 (an error under a strict sql_mode). Only the
            # target side is read for it (adaptive_target_refusal).
            "generated": _generated_extra(extra),
            # the column's OWN charset, not its table's: what an
            # `import_archived_` twin must be declared in to hold the
            # same bytes at the same capacity (archived_column_type)
            "charset": charset,
            "collation": collation,
            # a CARLOS JPA entity maps this column to a Java PRIMITIVE,
            # which cannot hold NULL (`primitive_fallback`). It is a fact
            # about CARLOS's own mapping, so it is stamped on every
            # introspection; only the TARGET side is ever read for it,
            # since the staging schema is OSCAR 19's and no entity maps
            # it.
            "primitive": c in primitive.get(t, ()),
        }
    return out


def _sql_str(value: str) -> str:
    """SQL string-literal escaping for the statement builders below.

    One line, kept as a local name because seventeen call sites read better
    with it; the escape and its reasoning live in util.sql_escape."""
    return sql_escape(value)


#: the identifier shape the import accepts from a clinic dump: every table
#: and column name of the OSCAR 19 schema (and every vendor-fork addition
#: seen so far) is plain ASCII word characters. Anything else is refused
#: by the ETL pre-checks before the first write — a name is never a
#: reason to start improvising SQL quoting.
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]+$")


def ident(name: str) -> str:
    """Backtick-quote an identifier with embedded backticks doubled. Every
    name that reaches SQL from the STAGED dump (table and column names
    the manifest does not know) goes through here: the statements run as
    the database root, so a crafted name must stay a name."""
    return "`" + str(name).replace("`", "``") + "`"


def unsafe_identifiers(src_info: Dict[str, Dict[str, dict]]) -> List[str]:
    """Staged table/column names outside IDENTIFIER_RE, as 'table' or
    'table.column' — the pre-check refuses the dump when any exist."""
    bad = []
    for table in sorted(src_info):
        if not IDENTIFIER_RE.match(table):
            bad.append(table)
        for column in sorted(src_info[table]):
            if not IDENTIFIER_RE.match(column):
                bad.append("{0}.{1}".format(table, column))
    return bad


# CARLOS's login accepts exactly this user-name shape and nothing else
# (its Java class: `Pattern.matches("[a-zA-Z0-9]{1,30}", userName)`, else
# the name becomes "Invalid Username" and the attempt fails before any
# password check). OSCAR 19 has no such rule, so a clinic can carry
# logins with '.', '_', '@' or '-' that CARLOS will refuse; those are
# reported (preflight `security-login-name`, P7 roles advisory), never
# renamed. The break-glass admin is CREATED by the import, so for it the
# rule is enforced: an earlier, wider pattern accepted `it.admin` and
# produced an administrator who could never log in (Ubuntu 26.04
# rehearsal). o19_preflight.py carries a standalone copy of this pattern;
# tests pin the two together and both to the Java class.
LOGIN_NAME_PATTERN = "^[a-zA-Z0-9]{1,30}$"
LOGIN_NAME_RE = re.compile(LOGIN_NAME_PATTERN)
ADMIN_USER_RE = LOGIN_NAME_RE


def validate_admin_user(name: Optional[str]) -> str:
    """The break-glass user name is interpolated into account SQL run as
    database root, must fit security.user_name (varchar 30), and must be
    a name CARLOS's login accepts (see LOGIN_NAME_PATTERN): letters and
    digits only, no quoting tricks."""
    if not name or not ADMIN_USER_RE.match(name):
        raise ValueError(
            "--admin-user must be 1 to 30 letters or digits (A-Z, a-z, "
            "0-9) -- CARLOS's login accepts no other characters, so a "
            "name with '.', '_', '@' or '-' could never sign in "
            "(got {0!r})".format(name))
    return name


def login_name_violations_sql(schema: str) -> str:
    """The `security.user_name` values in `schema` that CARLOS's login
    would refuse as "Invalid Username" (outside LOGIN_NAME_PATTERN).
    BINARY: the pattern is case-insensitive by construction, but a
    case-insensitive collation must not be what decides it."""
    return ("SELECT user_name FROM `{0}`.security WHERE BINARY user_name "
            "NOT REGEXP '{1}' ORDER BY user_name"
            .format(schema, LOGIN_NAME_PATTERN))


def enum_values(column_type: str) -> List[str]:
    """The literals of an `enum(...)` column type, with their SQL escapes
    left as written. Empty for any other type, so callers can ask
    unconditionally.

    Two escaping conventions, both of them MariaDB's, measured on 10.11
    for `enum('It''s','back\\slash')`: an embedded QUOTE comes back
    DOUBLED (`It''s`) and a backslash comes back backslash-escaped
    (`back\\slash`). Reading only the second splits the first member in
    two, and the enum sanitiser then emits an IN-list that does not
    contain the clinic's own value: every row holding it is rewritten to
    the column's DEFAULT, silently, by the CASE in `sanitize_expr`.

    The members are returned as written because that is what the
    sanitiser re-emits between quotes, and both spellings are already
    valid inside a SQL literal."""
    m = re.match(r"enum\((.*)\)$", column_type, re.I | re.S)
    if not m:
        return []
    return re.findall(r"'((?:[^'\\]|''|\\.)*)'", m.group(1))


def unquote_default(value: str) -> str:
    """A COLUMN_DEFAULT expression's own value, unescaped.

    MariaDB returns a string default as a quoted EXPRESSION, not as the
    value: measured on 10.11, a column defaulting to `it's` reports
    `'it''s'` and one defaulting to `p\\q` reports `'p\\\\q'`. Stripping
    only the outer quotes leaves the inner escaping in place, and
    `enum_fallback` then runs it through `_sql_str` a second time — so
    the fallback written into the target is `it''s`, two characters
    where the column's default is one.

    MySQL 5.x reports the bare value with no quotes at all; a value that
    is not quoted is returned unchanged."""
    if len(value) < 2 or value[0] != "'" or value[-1] != "'":
        return value
    body = value[1:-1]
    out = []
    i = 0
    while i < len(body):
        c = body[i]
        if c == "'" and body[i + 1:i + 2] == "'":
            out.append("'")
            i += 2
        elif c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"0": "\0", "n": "\n", "r": "\r", "t": "\t",
                        "b": "\b", "Z": "\x1a"}.get(nxt, nxt))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


# --------------------------------------------------------------------------
# pure statement generation
# --------------------------------------------------------------------------

def preseed_table(table: str) -> str:
    """The archive name under which a merge table's target rows are kept
    AS THEY WERE before the merge inserted anything.

    P7 cannot otherwise tell a CARLOS seed row from a clinic row the
    merge appended: after the insert both are simply live rows. This
    snapshot is what makes "the seed is untouched" and "the appended
    rows hold what staging held" two separable, checkable claims."""
    return table + "__preseed"


def idmap_table(parent: str) -> str:
    """Name of the archive-schema table holding `parent`'s old-id -> new-id
    map, written when a surrogate key had to be renumbered."""
    return "{0}__idmap".format(parent)


#: The slot a curated `value_exprs` expression leaves for the archive
#: schema when it reads a helper table the ETL builds there (the manifest
#: is generated once and cannot know the schema's name). Filled by
#: `source_expr` with str.replace, never str.format: the expression is
#: SQL, and any other brace in it must stay what it is.
ARCHIVE_SLOT = "{archive}"


def source_expr(table_entry: dict, target_col: str,
                repaired: Optional[set] = None,
                archive_schema: Optional[str] = None,
                nullable: Optional[bool] = None) -> str:
    """The SELECT expression feeding one target column.

    A column listed in the entry's `fk_remap` ({column: parent_table})
    reads through the parent's id map when archive_schema is given. An id
    the map does not know (the reference was already dangling in O19)
    becomes NULL on a nullable target — never the raw value, which on the
    target may denote an unrelated CARLOS SEED row of the same id — and
    keeps the raw value only where the column is NOT NULL (reported).

    A curated expression that reads an archive helper (`ARCHIVE_SLOT`)
    gets the schema filled in. WITHOUT an archive schema it is `NULL`:
    the callers that pass none run before the table loop, when no helper
    exists yet, so the value is not knowable there and SQL has a word
    for that. Those callers only READ, and each skips such a column
    (`archive_slot_columns`) rather than measure a NULL that is not the
    value. A statement that WRITES must never get it: `copy_statement`
    and `merge_statement` refuse to be built without the schema
    (`refuse_write_without_archive`)."""
    ve = table_entry.get("value_exprs", {})
    if target_col in ve:
        expr = ve[target_col]
        if ARCHIVE_SLOT not in expr:
            return expr
        if not archive_schema:
            return "NULL"
        return expr.replace(ARCHIVE_SLOT, ident(archive_schema))
    src = table_entry.get("renames", {}).get(target_col, target_col)
    # `ident`, not a bare backtick slot. Requirement B routes DUMP-SUPPLIED
    # column names through `renames` (with_archived_columns), so this is
    # one of the places a clinic's own fork can put a name into SQL. The
    # pre-check at run_etl refuses anything outside [A-Za-z0-9_$] before
    # the first write, and that gate still stands -- but this module's own
    # rule is that every name reaching SQL from the staged dump is
    # doubled here, and a second line of defence costs nothing.
    expr = "s.{0}".format(ident(src))
    if repaired and target_col in repaired:
        expr = repair_expr(expr, target_col in table_entry.get("_exact_charset_columns", ()),
                           table_entry.get(PROTECT_CHARSET_RESIDUALS, True))
    parent = table_entry.get("fk_remap", {}).get(target_col)
    if parent and archive_schema:
        lookup = "(SELECT m.new_id FROM `{0}`.`{1}` m WHERE m.old_id = {2})" \
            .format(archive_schema, idmap_table(parent), expr)
        expr = lookup if nullable else "IFNULL({0}, {1})".format(
            lookup, expr)
    return expr


def archive_slot_columns(entry: dict) -> List[str]:
    """The entry's columns whose curated expression reads an archive
    helper, and so has no value until the helper is built."""
    ve = entry.get("value_exprs", {})
    return [c for c in entry.get("cols", [])
            if ARCHIVE_SLOT in ve.get(c, "")]


def refuse_write_without_archive(table: str, entry: dict,
                                 archive_schema: Optional[str]) -> None:
    """A write built without the archive schema would store NULL -- or
    whatever NULL falls to -- where a helper holds the value. Raised,
    not reported: it is a fault in the caller, never in a dump."""
    if archive_schema:
        return
    cols = archive_slot_columns(entry)
    if cols:
        raise ValueError(
            "{0}: column(s) {1} are read from an archive helper table; "
            "the statement that writes them cannot be built without the "
            "archive schema".format(table, ", ".join(cols)))


#: The literal a NULL falls to on a NOT NULL target, BY TARGET TYPE.
#:
#: MEASURED on MariaDB 10.11 under non-strict SQL mode, through
#: INSERT ... SELECT -- the form the copy uses, and the only one that
#: coerces at all: a literal `VALUES (NULL)` into a NOT NULL column is
#: ERROR 1048 even in non-strict mode. Two results that reasoning would
#: have got wrong:
#:
#:   * the column's own DEFAULT is NOT used. `int NOT NULL DEFAULT 7`
#:     stores 0 and `varchar(10) NOT NULL DEFAULT 'x'` stores '' -- the
#:     TYPE's implicit zero, every time.
#:   * `timestamp NOT NULL` is the exception: it stores CURRENT_TIMESTAMP
#:     (with a literal DEFAULT as much as with DEFAULT CURRENT_TIMESTAMP).
#:     No static literal reproduces that, so it is deliberately absent
#:     here -- see `value_comparison`, which relaxes the check instead of
#:     the write changing what the server stamps.
_NOT_NULL_ZERO = {
    "date": "'0000-00-00'",
    "datetime": "'0000-00-00 00:00:00'",
    "time": "'00:00:00'",
    # `bit` needs the INTEGER zero, and getting this wrong is invisible
    # in the write. MEASURED on MariaDB 10.11: with `IFNULL(s.b, b'0')`
    # or `IFNULL(s.b, '')` the copy still STORES the right value, but
    # the result type becomes a binary string, so the value check's
    # `d.b <=> IFNULL(s.b, ...)` is FALSE for every row whose source was
    # NOT null -- P4 parity then fails a faithful import on rows that
    # never needed a substitution at all. `0` keeps the comparison
    # numeric and both rows agree.
    "bit": "0",
    # `year` is the other numeric-like type the string default gets
    # wrong, and unlike `bit` it gets it wrong only in the REPORT.
    # MEASURED on MariaDB 10.11: `IFNULL(s.y, '')` and `IFNULL(s.y, 0)`
    # both STORE 0000 and both satisfy the value check, so the copy was
    # never at risk -- but `required_fallback` also supplies the literal
    # `not_null_coercion_lines` prints, and telling an operator a column
    # now holds '' when the server stored 0000 sends them looking for
    # the wrong thing in their own data.
    "year": "0",
}


def not_null_fallback(dst_info: dict) -> Optional[str]:
    """The literal a NULL falls to on this NOT NULL column, or None when
    the server's substitution cannot be written as one (`timestamp`) or
    is already handled (`enum`, by the CASE in `sanitize_expr`)."""
    if dst_info.get("nullable"):
        return None
    dtype = (dst_info.get("type") or "").lower()
    if dtype in ("timestamp", "enum"):
        return None
    if dtype in _NOT_NULL_ZERO:
        return _NOT_NULL_ZERO[dtype]
    if dtype in NUMERIC_TYPES:
        return "0"
    return "''"


def primitive_fallback(dst_info: dict) -> Optional[str]:
    """The literal a NULL must fall to because CARLOS maps this column to
    a Java PRIMITIVE, or None when the column is not one.

    A NOT NULL column is already handled by `not_null_fallback` (the
    server substitutes and that function models the substitution). This
    is the other half, and the one no schema rule catches: a column the
    schema leaves NULLABLE that the entity maps as `int`, `boolean`,
    `long`. Hibernate throws `IllegalArgumentException: Can not set int
    field ... to null value` hydrating such a row, so the page that
    reads it answers HTTP 500 -- measured on a migrated clinic, where
    every provider holding a message got a 500 on the schedule because
    `messagelisttbl.destinationFacilityId` was NULL.

    The value is the TYPE's zero, deliberately, and not the column's
    DEFAULT: it is what the Java field itself holds when nothing sets it
    (`int x;` is 0, `boolean b;` is false), so a row the import writes
    reads back the way a row the application writes does. Columns whose
    DEFAULT is not NULL never reach here -- they are simply left out of
    the INSERT and the server stores the default."""
    if not dst_info.get("primitive") or not dst_info.get("nullable"):
        return None
    dtype = (dst_info.get("type") or "").lower()
    if dtype in ("timestamp", "enum"):
        # a primitive never maps to either; leaving them alone keeps the
        # enum CASE and the timestamp relaxation the only owners of those
        return None
    if dtype in _NOT_NULL_ZERO:
        return _NOT_NULL_ZERO[dtype]
    if dtype in NUMERIC_TYPES:
        return "0"
    return "''"


def required_fallback(dst_info: dict) -> Optional[str]:
    """The literal a NULL falls to in a column CARLOS cannot read as
    NULL -- because the schema declares it NOT NULL, or because the
    entity maps it to a Java primitive. One accessor so the copy, the
    value check and the report cannot disagree about which columns
    those are."""
    fallback = not_null_fallback(dst_info)
    if fallback is not None:
        return fallback
    return primitive_fallback(dst_info)


def primitive_supplied_columns(entry: dict, dst_cols: Dict[str, dict]
                               ) -> List[Tuple[str, str]]:
    """[(column, literal)] for every primitive-mapped target column this
    table's copy would otherwise leave NULL.

    These are columns the OSCAR 19 dump does not carry at all -- CARLOS
    added them after the fork -- so there is no source expression to
    sanitize and the INSERT simply omitted them. Omitting a column with
    a DEFAULT stores the default and omitting a NOT NULL one stores the
    type zero, and both of those are readable; only a NULLABLE column
    whose default is NULL ends up holding NULL, and that is the row
    Hibernate cannot hydrate. So this is the narrowest possible set: the
    columns where doing nothing produces an unreadable row."""
    # The native readers project nullable historical values directly. Supplying
    # a primitive fallback would invent answers missing from older layouts.
    if entry.get("native_form") == o19forms.RULE:
        return []
    cols = set(entry["cols"])
    out = []
    for col in sorted(dst_cols):
        info = dst_cols[col]
        if col in cols or not info.get("primitive"):
            continue
        if info.get("auto_increment") or not info.get("nullable"):
            continue
        if info.get("default") is not None:
            continue
        literal = primitive_fallback(info)
        if literal is not None:
            out.append((col, literal))
    return out


def sanitize_expr(expr: str, dst_info: dict) -> str:
    """Wrap zero-date, enum and NOT NULL sanitizers around a source
    expression.

    The NOT NULL wrap is what keeps the copy and its own value check
    telling the same story. OSCAR 19 leaves nullable what CARLOS made
    NOT NULL (`document.restrictToProgram`,
    `professionalSpecialists.hideFromView` are the two in the stock
    schema), the INSERT ... SELECT silently stored the type's zero, and
    `copy_value_mismatch_sql` -- comparing the expression it thought was
    written against the value actually stored -- then failed P4 row
    parity on a faithful import, with no flag that clears it. Making the
    substitution EXPLICIT means the check models the write again, and
    `not_null_coercion_lines` reports it so it is never silent."""
    dtype = dst_info["type"]
    if dtype in ("date", "datetime", "timestamp") and dst_info["nullable"]:
        zero = "0000-00-00" if dtype == "date" else "0000-00-00 00:00:00"
        expr = "NULLIF({0}, '{1}')".format(expr, zero)
    if dtype == "enum":
        values = enum_values(dst_info["column_type"])
        if values:
            # a NULL source stays NULL on a nullable target (NULL IN (...)
            # is NULL and would otherwise fall to the default branch)
            null_case = ("WHEN {0} IS NULL THEN NULL ".format(expr)
                         if dst_info["nullable"] else "")
            expr = "CASE {0}WHEN {1} IN ({2}) THEN {1} ELSE {3} END".format(
                null_case, expr,
                ", ".join("'{0}'".format(v) for v in values),
                enum_fallback(dst_info, values))
    fallback = required_fallback(dst_info)
    if fallback is not None:
        expr = "IFNULL({0}, {1})".format(expr, fallback)
    return expr


def enum_fallback(dst_info: dict, values: List[str]) -> str:
    """SQL literal an out-of-set enum value falls to: the column's own
    DEFAULT when it has one (DEFAULT is not addressable inside CASE, so
    the introspected value is inlined), else NULL when nullable, else the
    first member (MySQL's own implicit choice)."""
    default = dst_info.get("default")
    if dst_info.get("has_default") and default is not None:
        return "'{0}'".format(_sql_str(default))
    if dst_info["nullable"]:
        return "NULL"
    return "'{0}'".format(values[0])


def not_null_coercion_count_sql(table: str, entry: dict, src_schema: str,
                                dst_cols: Dict[str, dict],
                                repaired: Optional[set] = None,
                                archive_schema: Optional[str] = None
                                ) -> List[Tuple[str, str]]:
    """(column, COUNT-sql) pairs counting source rows that are NULL in a
    column CARLOS declares NOT NULL — reported so the substitution the
    server makes is never silent (the rows themselves still copy)."""
    if entry.get("native_form") == o19forms.RULE:
        return []
    out = []
    for c in entry["cols"]:
        info = dst_cols.get(c)
        if not info:
            continue
        # NOT NULL columns (the server substitutes) and nullable columns
        # a CARLOS entity maps to a Java primitive (the ETL substitutes,
        # `primitive_fallback`): both change a value the clinic had, and
        # both belong in the report for the same reason
        if info.get("nullable") and not info.get("primitive"):
            continue
        if c in (entry.get("archived_cols") or {}):
            continue          # copied verbatim into a column of the
        if (info.get("type") or "").lower() == "enum":
            continue          # the enum CASE already owns this column
        if c in archive_slot_columns(entry):
            # read from an archive helper this run has not built yet
            # (see below), and never NULL once it has: the helper holds
            # a value for every source row, and what it changed is
            # counted by its own report lines (consent_live_count_sql)
            continue
        # archive_schema is deliberately NOT passed: this count runs
        # BEFORE the table loop, and a merge parent's `__idmap` does not
        # exist until its own table is processed -- built with the
        # lookup, an fk_remap column asks for a table that is not there
        # yet (ERROR 1146, measured against LookupListItem on a live
        # rehearsal). Dropping the lookup is also the RIGHT measure: the
        # question here is how many rows CARLOS's NOT NULL forced a
        # substitution on, while a row whose id the map does not know
        # keeps its raw value and is reported by fk_unmapped_count_sql.
        expr = source_expr(entry, c, repaired, None, info.get("nullable"))
        out.append((c, "SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE {2} IS "
                       "NULL".format(src_schema, table, expr)))
    return out


def not_null_coercion_lines(query, src_schema: str, arch_schema: str,
                            dst_info: Dict[str, Dict[str, dict]],
                            effective: Dict[str, dict],
                            repairs: Dict[str, set]) -> List[str]:
    """Report lines for NULLs landing in a column CARLOS requires.

    OSCAR 19 left nullable what CARLOS made NOT NULL, and the server
    substitutes rather than refusing: the type's zero for most columns,
    and the CURRENT_TIMESTAMP of the import for a NOT NULL `timestamp`.
    Both are recorded here for the same reason the enum fallback is —
    a value the import CHANGED is a value the operator has to see."""
    lines: List[str] = []
    for table in sorted(effective):
        for col, sql in not_null_coercion_count_sql(
                table, effective[table], src_schema, dst_info[table],
                repairs.get(table), arch_schema):
            n = int(query(sql)[0][0])
            if not n:
                continue
            info = dst_info[table][col]
            fallback = required_fallback(info)
            became = (fallback if fallback is not None
                      else "the import's own timestamp")
            lines.append(
                "{0}.{1}: {2} row(s) hold NULL where CARLOS requires a "
                "value; stored as {3}".format(table, col, n, became))
    return lines


def primitive_supplied_lines(dst_info: Dict[str, Dict[str, dict]],
                             effective: Dict[str, dict]) -> List[str]:
    """Report lines for columns the OSCAR 19 dump does not carry at all
    and the import supplies, because a CARLOS entity maps them to a Java
    primitive that cannot hold NULL.

    Per TABLE, not per row: there is no source value to count, and every
    row copied gets the same literal. Reported for the same reason the
    coercions are -- a value the operator did not supply is a value the
    operator has to see."""
    lines: List[str] = []
    for table in sorted(effective):
        cols = dst_info.get(table)
        if not cols:
            continue
        for col, literal in primitive_supplied_columns(
                effective[table], cols):
            lines.append(
                "{0}.{1}: not in the OSCAR 19 dump; CARLOS maps it as a "
                "Java primitive, so every row is written {2}"
                .format(table, col, literal))
    return lines


def enum_fallback_count_sql(table: str, entry: dict, src_schema: str,
                            dst_cols: Dict[str, dict],
                            repaired: Optional[set] = None,
                            archive_schema: Optional[str] = None
                            ) -> List[Tuple[str, str]]:
    """(column, COUNT-sql) pairs counting the source rows whose enum value
    is outside the target's set — reported so the fallback is never
    silent (the rows themselves still copy)."""
    out = []
    for c in entry["cols"]:
        info = dst_cols.get(c)
        if not info or info["type"] != "enum":
            continue
        values = enum_values(info["column_type"])
        if not values:
            continue
        if c in archive_slot_columns(entry):
            continue          # no helper yet: this runs before the loop
        expr = source_expr(entry, c, repaired, archive_schema)
        # a NULL source value on a NOT NULL target falls back as well
        null_clause = ("" if info["nullable"]
                       else " OR {0} IS NULL".format(expr))
        out.append((c, "SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE ({2} IS "
                       "NOT NULL AND {2} NOT IN ({3})){4}".format(
                           src_schema, table, expr,
                           ", ".join("'{0}'".format(v) for v in values),
                           null_clause)))
    return out


def copy_statement(table: str, entry: dict, src_schema: str,
                   dst_schema: str, dst_cols: Dict[str, dict],
                   repaired: Optional[set] = None,
                   window: Optional[Tuple[int, int]] = None,
                   archive_schema: Optional[str] = None) -> str:
    """The `INSERT ... SELECT` that copies one manifest table from staging
    into the target.

    Only the manifest's columns are named, each through `source_expr`
    (rename, curated expression, id remap or charset repair) and then
    `sanitize_expr`, which rewrites a zero date to NULL on a nullable
    target and folds an enum value the target's set does not carry to its
    fallback. Width is NOT rewritten here: an overlong value is counted
    before the copy and refused, never silently truncated. `window`
    restricts it to one id range for a chunked table; `repaired` names
    the columns whose double-encoded text this run rewrites."""
    refuse_write_without_archive(table, entry, archive_schema)
    cols = entry["cols"]
    supplied = primitive_supplied_columns(entry, dst_cols)
    targets = ", ".join(
        "`{0}`".format(c) for c in cols + [c for c, _ in supplied])
    # an `import_archived_` column is a verbatim copy of a source column
    # into a target column of the source's own type: nothing to sanitize,
    # and sanitizing anyway would rewrite a zero date to NULL and make
    # the archive differ from what the clinic had
    exprs = ", ".join(
        [written_expr(entry, c, dst_cols, repaired, archive_schema) for c in cols]
        # a column CARLOS added after the fork and maps as a Java
        # primitive: no source to select, and NULL is a row the
        # application cannot load
        + [literal for _, literal in supplied])
    sql = ("INSERT INTO `{0}`.`{1}` ({2}) SELECT {3} FROM `{4}`.`{1}` s"
           .format(dst_schema, table, targets, exprs, src_schema))
    conditions = []
    if entry.get(o19billing.GENERATION_FILES):
        conditions.append(o19billing.retained_predicate(table, archive_schema))
    copied = o19forms.copied_rows(table, entry, src_schema)
    if copied:
        conditions.append(copied)
    if window:
        chunk = entry["chunk_by"]
        conditions.append("s.`{0}` > {1} AND s.`{0}` <= {2}".format(chunk, *window))
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    return sql


def target_key_expr(expr: str, info: dict) -> str:
    """Interpret a source key with the destination column's comparisons."""
    dtype = info.get("type")
    if dtype in ("tinyint", "smallint", "mediumint", "int", "integer", "bigint", "bit"):
        return "CAST({0} AS {1})".format(expr, "UNSIGNED" if "unsigned" in info.get("column_type", "").lower() or dtype == "bit" else "SIGNED")
    if dtype in ("decimal", "numeric"):
        match = re.search(r"\((\d+)\s*,\s*(\d+)\)", info.get("column_type", ""))
        if match:
            return "CAST({0} AS DECIMAL({1},{2}))".format(expr, *match.groups())
    if dtype in ("float", "double", "real"):
        return "CAST({0} AS {1})".format(expr, "FLOAT" if dtype == "float" else "DOUBLE")
    if dtype in COLLATED_TYPES and info.get("charset") and info.get("collation"):
        charset, collation = info["charset"], info["collation"]
        if not (_CHARSET_NAME_RE.fullmatch(charset) and _CHARSET_NAME_RE.fullmatch(collation)):
            raise ValueError("invalid target character set/collation metadata")
        return "CONVERT({0} USING {1}) COLLATE {2}".format(expr, charset, collation)
    return expr


#: The prefix that runs one statement with MariaDB's subquery cache off.
#: The cache keys a correlated subquery's answer on the OUTER row's
#: referenced column values, looked up under that column's own collation.
#: A staging `status` is case-insensitive latin1, so with the cache on,
#: the answer computed for `a` was reused for `A` however exactly the
#: subquery itself compared them: `A` was taken for CARLOS's `a` and
#: never appended (carlos issue #6479 A, reproduced on MariaDB 10.11).
NO_SUBQUERY_CACHE = "SET STATEMENT optimizer_switch='subquery_cache=off' FOR "


def exact_key_statement(entry: dict, sql: str) -> str:
    """`sql` with the subquery cache off when `entry` has exact merge
    keys, else `sql` unchanged.

    For the statements whose correlated subquery takes a STAGING row as
    its outer row -- the merge's anti-join and the counts and checks
    shaped like it. A subquery whose outer row is a CARLOS row needs
    nothing: an exact key's target column is binary-collated
    (appointment_status.status is utf8mb4_bin since V1.0.59.6), so the
    cache cannot fold two codes there. Only a whole statement can carry
    the prefix; a builder whose SQL a caller embeds or extends returns it
    bare, and the caller applies this at the point it runs it."""
    if entry.get("exact_keys"):
        return NO_SUBQUERY_CACHE + sql
    return sql


def merge_key_exprs(entry: dict, archive_schema: Optional[str] = None,
                    dst_cols: Optional[Dict[str, dict]] = None
                    ) -> List[str]:
    """The source-side expression for each merge key — what the insert
    actually stores, so the anti-join, the insert and the id map all
    agree on what a row's key is.

    A key the manifest lists in `exact_keys` is compared byte for byte
    whatever the target column's collation: the expression becomes a
    binary string, and MariaDB compares a binary string with a character
    column as bytes. Appointment status codes need this -- `t` and `T`
    are two stock statuses, and a folding collation made a clinic's `A`
    the twin of CARLOS's `a` (carlos issue #6479)."""
    exact = set(entry.get("exact_keys") or ())
    out = []
    for k in entry["merge_keys"]:
        # `k in dst_cols` as well as `dst_cols`: a caller can hold an
        # introspection that does not carry this key (a target column
        # renamed out from under the manifest), and the guard below
        # already reads it that way. Crashing here would take down the
        # parity check rather than the merge that is actually broken.
        expr = source_expr(entry, k, None, archive_schema,
                           dst_cols[k]["nullable"]
                           if dst_cols and k in dst_cols else None)
        if dst_cols and k in dst_cols:
            expr = sanitize_expr(expr, dst_cols[k])
            expr = target_key_expr(expr, dst_cols[k])
        if k in exact:
            expr = "CAST({0} AS BINARY)".format(expr)
        out.append(expr)
    return out


def target_key_columns(entry: dict, alias: Optional[str] = None
                       ) -> List[str]:
    """The TARGET side's merge key columns, as a partition or comparison
    reads them: an `exact_keys` column as a binary string, so the target's
    own twins group the way `merge_join` pairs them."""
    exact = set(entry.get("exact_keys") or ())
    out = []
    for k in entry["merge_keys"]:
        col = "{0}.{1}".format(alias, ident(k)) if alias else ident(k)
        out.append("CAST({0} AS BINARY)".format(col) if k in exact else col)
    return out


def merge_join(entry: dict, archive_schema: Optional[str] = None,
               dst_cols: Optional[Dict[str, dict]] = None,
               dst_alias: str = "d") -> str:
    """Natural-key join between the target alias (default d) and source
    alias s. The source side carries the SAME expression the insert
    stores (id remap, zero-date NULLIF, enum fallback)."""
    exprs = merge_key_exprs(entry, archive_schema, dst_cols)
    return " AND ".join(
        "{0}.`{1}` <=> {2}".format(dst_alias, k, expr)
        for k, expr in zip(entry["merge_keys"], exprs))


def merge_statement(table: str, entry: dict, src_schema: str,
                    dst_schema: str, dst_cols: Dict[str, dict],
                    repaired: Optional[set] = None,
                    archive_schema: Optional[str] = None) -> str:
    """Anti-join on the natural key: CARLOS seed rows win, clinic-added
    rows append. A surrogate integer PK is left out of the insert so
    AUTO_INCREMENT assigns fresh ids (clinic ids could collide with
    seeds); rows are appended in source-id order so the id map can pair
    them deterministically (idmap_statements).

    The NOT EXISTS reads the table this statement inserts into, which
    raises a fair question: does it see rows the same statement just
    added? On MariaDB 10.11 it does NOT -- verified by running it, not by
    reading the manual, in
    scripts/migration/o19/verify_sql_semantics.py. So a clinic table
    holding twins on the natural key copies BOTH of them, which is the
    behaviour this wants: the seed is what the clinic's row loses to, and
    the clinic's own duplicates are the clinic's data. Deduplicating them
    here would be silent loss.

    That does leave two live rows sharing a key, and children are remapped
    through the id map -- so idmap_statements pairs twin n with target
    twin n rather than collapsing both onto the first. The same script
    checks that every source id ends up mapped, across four seed/staging
    shapes; removing the surplus-twin fallback breaks three of them."""
    refuse_write_without_archive(table, entry, archive_schema)
    surrogate = entry.get("surrogate_pk")
    archived = entry.get("archived_cols") or {}
    cols = [c for c in entry["cols"] if c != surrogate]
    supplied = [(c, literal) for c, literal
                in primitive_supplied_columns(entry, dst_cols)
                if c != surrogate]
    targets = ", ".join(
        "`{0}`".format(c) for c in cols + [c for c, _ in supplied])
    exprs = ", ".join(
        [source_expr(entry, c, repaired, archive_schema,
                     dst_cols[c]["nullable"])
         if c in archived else
         sanitize_expr(source_expr(entry, c, repaired, archive_schema,
                                   dst_cols[c]["nullable"]),
                       dst_cols[c])
         for c in cols]
        + [literal for _, literal in supplied])
    sql = ("INSERT INTO `{0}`.`{1}` ({2}) SELECT {3} FROM `{4}`.`{1}` s "
           "WHERE NOT EXISTS (SELECT 1 FROM `{0}`.`{1}` d WHERE {5})"
           .format(dst_schema, table, targets, exprs, src_schema,
                   merge_join(entry, archive_schema, dst_cols)))
    if entry.get("merge_exclude"):
        # rows of removed modules the merge must not carry (manifest
        # MERGE_EXCLUDE; the predicate addresses the staging alias s)
        sql += " AND NOT ({0})".format(entry["merge_exclude"])
    if surrogate:
        sql += " ORDER BY s.`{0}`".format(surrogate)
    return exact_key_statement(entry, sql)


def archived_backfill_statement(table: str, entry: dict, src_schema: str,
                                dst_schema: str,
                                dst_cols: Dict[str, dict],
                                archive_schema: Optional[str] = None
                                ) -> Optional[str]:
    """The UPDATE that carries a merge table's `import_archived_` values
    onto rows the merge did NOT insert, or None when there are none.

    A merge keeps CARLOS's row on a shared natural key, so a clinic row
    with a target twin never passes through `merge_statement` -- and its
    unmapped columns would be the one population requirement B still
    orphaned. The join is the merge's own natural-key join, so it pairs
    exactly the rows the anti-join rejected.

    Idempotent by construction: it assigns the same source value every
    time, and `merge_exclude` rows are left alone here as they are
    there."""
    archived = entry.get("archived_cols") or {}
    if not archived:
        return None
    sets = ", ".join(
        "d.`{0}` = s.`{1}`".format(target, source)
        for target, source in sorted(archived.items()))
    sql = ("UPDATE `{0}`.`{1}` d JOIN {2} s ON {3} SET {4}"
           .format(dst_schema, table,
                   backfill_source(table, entry, src_schema,
                                   archive_schema, dst_cols),
                   merge_join(entry, archive_schema, dst_cols), sets))
    where = []
    if entry.get("merge_exclude"):
        where.append("NOT ({0})".format(entry["merge_exclude"]))
    seeded = preseed_exists(table, entry, archive_schema)
    if seeded:
        # ONLY the rows the merge did not insert. An appended row already
        # carries its own source row's values from the INSERT, and a
        # clinic holding twins on a key CARLOS does NOT seed gets both of
        # them appended -- so an unrestricted UPDATE joined the surviving
        # source row to BOTH target rows and overwrote the second one's
        # value with the first's. The pre-merge snapshot is taken before
        # the insert, so it names exactly the seed rows this backfill is
        # for.
        where.append(seeded)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return sql


def preseed_exists(table: str, entry: dict,
                   archive_schema: Optional[str] = None,
                   dst_alias: str = "d",
                   source_exprs: Optional[List[str]] = None
                   ) -> Optional[str]:
    """`EXISTS (...)` matching a target row that was there BEFORE the
    merge, or None when no archive schema is available.

    `preseed_table` is the target as it stood before the insert, so a row
    it holds on the natural key is a CARLOS seed row and a row it does
    not is one the merge appended. Nothing else can tell them apart
    afterwards: both are simply live rows.

    `source_exprs` is for the one caller whose alias is the STAGING
    table rather than the target (`twin_surplus`): the snapshot holds
    what the merge STORES, so a raw staging value has to be normalised
    the way the join normalises it before the two can be compared --
    `property`'s `provider_no` is `''` in staging and NULL in the seed,
    and compared raw the seed row is never found."""
    keys = entry.get("merge_keys") or ()
    if not archive_schema or not keys:
        return None
    exprs = source_exprs or target_key_columns(entry, dst_alias)
    match = " AND ".join(
        "p.`{0}` <=> {1}".format(k, e) for k, e in zip(keys, exprs))
    return ("EXISTS (SELECT 1 FROM `{0}`.{1} p WHERE {2})".format(
        archive_schema, ident(preseed_table(table)), match))


def merge_twin_partition(entry: dict,
                         archive_schema: Optional[str] = None,
                         dst_cols: Optional[Dict[str, dict]] = None
                         ) -> List[str]:
    """The staging-side key EXPRESSIONS a merge table's twins group by --
    the same ones `merge_join` matches on, against source alias `s`.

    The expressions, not the raw columns. What makes two staging rows
    twins is not that they look alike but that they land on the SAME
    target row, and that is decided by the join: `property`'s
    `provider_no` key carries `NULLIF(s.`provider_no`, '')`, so a
    clinic holding `('faxEnable', '')` and `('faxEnable', NULL)` has two
    rows whose RAW values differ and whose stored keys are both NULL.
    Partitioned raw, both survived `backfill_source` and the UPDATE
    joined both to the one seed row, assigning from whichever MySQL
    chose; `twin_surplus` counted two groups where one value can land,
    and `archived_column_parity` failed a correct import with a mismatch
    no flag clears. `archived_backfill_statement` and
    `archived_column_parity` must group identically to each other AND to
    the join, or the check and the write disagree about how many values
    can reach the live column."""
    return merge_key_exprs(entry, archive_schema, dst_cols)


def backfill_source(table: str, entry: dict, src_schema: str,
                    archive_schema: Optional[str] = None,
                    dst_cols: Optional[Dict[str, dict]] = None) -> str:
    """The backfill's source: ONE staging row per natural-key twin group,
    preferring a row that actually carries a value.

    A clinic table can hold two rows on the same natural key -- neither
    OSCAR 19 nor CARLOS puts a UNIQUE index on `property(name,
    provider_no)`, and the seed holds many of those keys. When CARLOS's
    seed wins the key, both clinic rows lose it, and ONE live
    `import_archived_` column on ONE seed row cannot hold both values;
    the surplus keeps its `o19_archive` copy alone, which is the
    documented policy for a seed-overridden merge row.

    What was wrong was not that: it was that the UPDATE joined every
    twin and MySQL assigned from an arbitrary one, so a blank twin could
    win over one carrying data, and `archived_column_parity` -- counting
    rows on one side and rows on the other -- then failed a correct
    import with a mismatch no flag can clear. Ordering NULLs last makes
    the winner both deterministic and the one worth keeping."""
    partition = merge_twin_partition(entry, archive_schema, dst_cols)
    archived = entry.get("archived_cols") or {}
    if not partition or not archived:
        return "`{0}`.`{1}`".format(src_schema, table)
    order = ", ".join(
        "({0} IS NULL), {0}".format(ident(source))
        for _target, source in sorted(archived.items()))
    # the inner alias is `s` because the partition expressions are the
    # join's own, written against `s`; it is shadowed by the outer
    # UPDATE's `s` only outside this subquery, which is exactly right
    return ("(SELECT * FROM (SELECT s.*, ROW_NUMBER() OVER (PARTITION BY "
            "{0} ORDER BY {1}) AS o19_twin_rank FROM `{2}`.`{3}` s) r "
            "WHERE r.o19_twin_rank = 1)".format(
                ", ".join(partition), order, src_schema, table))


def merge_overridden_count_sql(table: str, entry: dict, src_schema: str,
                               dst_schema: str, dst_cols: Dict[str, dict],
                               archive_schema: Optional[str] = None) -> str:
    """Staging rows of a merge table that will NOT become live rows: the
    positive of `merge_statement`'s anti-join (a target twin already
    holds the natural key, so CARLOS's row wins) plus the `merge_exclude`
    rows the merge is told to leave behind.

    Must be counted BEFORE the merge runs. Afterwards every staging row
    has a target twin -- including the ones the merge itself inserted --
    so the same query answers "all of them" and the distinction is gone.
    """
    sql = ("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE EXISTS (SELECT 1 "
           "FROM `{2}`.`{1}` d WHERE {3})".format(
               src_schema, table, dst_schema,
               merge_join(entry, archive_schema, dst_cols)))
    if entry.get("merge_exclude"):
        sql += " OR ({0})".format(entry["merge_exclude"])
    return exact_key_statement(entry, sql)


def merge_missing_count_sql(table: str, entry: dict, src_schema: str,
                            dst_schema: str, dst_cols: Dict[str, dict],
                            archive_schema: Optional[str] = None,
                            exclude: Optional[str] = None) -> str:
    """Staging rows of a merge table that have NO target twin on the
    natural key — the reverse of the merge's own anti-join, so after the
    merge the count must be 0 (excluded removed-module rows aside).
    `exclude` is a further staging-side predicate (alias `s`) for rows a
    later step deliberately removes from the target again."""
    sql = ("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE NOT EXISTS (SELECT 1 "
           "FROM `{2}`.`{1}` d WHERE {3})".format(
               src_schema, table, dst_schema,
               merge_join(entry, archive_schema, dst_cols)))
    for predicate in (entry.get("merge_exclude"), exclude):
        if predicate:
            sql += " AND NOT ({0})".format(predicate)
    return exact_key_statement(entry, sql)


def _stock_literal(value) -> str:
    """One stock value as SQL: NULL, an integer, or a string literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("unsupported stock value: {0!r}".format(value))
    if isinstance(value, int):
        return str(value)
    return "'{0}'".format(_sql_str(value))


def clinic_wins_columns(entry: dict,
                        dst_cols: Optional[Dict[str, dict]] = None
                        ) -> List[str]:
    """The `clinic_wins` columns this import can write: the ones the
    effective entry still copies (`effective_entry` drops a column the
    clinic's patch level does not have) and, given `dst_cols`, the live
    table has. A column the dump lacks holds no clinic value, so it stays
    CARLOS's, and the stock comparison leaves it out."""
    have = set(entry.get("cols") or ())
    return [c for c in (entry.get("clinic_wins") or {}).get("cols") or ()
            if c in have and (dst_cols is None or c in dst_cols)]


def stock_match_predicate(table: str, entry: dict, alias: str = "s"
                          ) -> str:
    """TRUE when staging row `alias` is, on the merge key and every
    `clinic_wins` column the dump has, one of the stock OSCAR rows the
    manifest lists.

    Raw staging values, compared exactly: a string as a utf8mb4 binary
    string (case and accents count, as `value_comparison` counts them),
    with NULL-safe equality. A row that matches is one the
    clinic never changed, and CARLOS's seed row keeps its values; any
    difference at all is the clinic's own label, and wins. A column the
    dump lacks is left out of the comparison (`clinic_wins_columns`), as
    the preflight leaves it out."""
    rule = entry.get("clinic_wins") or {}
    stock = rule.get("stock") or []
    cols = list(entry["merge_keys"]) + list(rule.get("cols") or [])
    if not stock:
        raise ValueError("{0}: a clinic-wins rule needs stock rows".format(table))
    compared = set(entry["merge_keys"]) | set(clinic_wins_columns(entry))
    renames = entry.get("renames", {})
    terms = []
    for row in stock:
        if len(row) != len(cols):
            raise ValueError("{0}: a stock row has {1} values for {2} "
                             "columns".format(table, len(row), len(cols)))
        parts = []
        for col, value in zip(cols, row):
            if col not in compared:
                continue
            expr = "{0}.{1}".format(alias, ident(renames.get(col, col)))
            if value is None:
                parts.append("{0} IS NULL".format(expr))
            elif isinstance(value, str):
                parts.append("BINARY CONVERT({0} USING utf8mb4) <=> "
                             "BINARY CONVERT({1} USING utf8mb4)".format(
                                 expr, _stock_literal(value)))
            else:
                parts.append("{0} <=> {1}".format(
                    expr, _stock_literal(value)))
        terms.append("(" + " AND ".join(parts) + ")")
    return "(" + " OR ".join(terms) + ")"


def clinic_wins_source(table: str, entry: dict, src_schema: str,
                       archive_schema: Optional[str] = None,
                       dst_cols: Optional[Dict[str, dict]] = None) -> str:
    """The staging rows whose values replace CARLOS's on a shared key:
    rows that are NOT stock, one per key.

    One per key because a clinic table may hold two rows on one status
    code and a single live row can take only one set of values: the
    lowest id wins, so the choice is deterministic and the same one the
    P7 check reads. Partitioned by the join's own key expressions, as
    `backfill_source` is, so "one per key" means one per row the join can
    reach."""
    partition = merge_key_exprs(entry, archive_schema, dst_cols)
    surrogate = entry.get("surrogate_pk")
    order = ("s.{0}".format(ident(surrogate)) if surrogate
             else ", ".join(partition))
    where = "NOT {0}".format(stock_match_predicate(table, entry))
    if entry.get("merge_exclude"):
        where += " AND NOT ({0})".format(entry["merge_exclude"])
    return ("(SELECT * FROM (SELECT s.*, ROW_NUMBER() OVER (PARTITION BY "
            "{0} ORDER BY {1}) AS o19_clinic_rank FROM `{2}`.`{3}` s "
            "WHERE {4}) r WHERE r.o19_clinic_rank = 1)".format(
                ", ".join(partition), order, src_schema, table, where))


def clinic_wins_statement(table: str, entry: dict, src_schema: str,
                          dst_schema: str, dst_cols: Dict[str, dict],
                          repaired: Optional[set] = None,
                          archive_schema: Optional[str] = None
                          ) -> Optional[str]:
    """The UPDATE that lets a clinic-customised row win over the CARLOS
    seed row on its key, or None when the table has no `clinic_wins`.

    The merge itself keeps CARLOS's row on a shared key and appends the
    rest; this then writes the clinic's values for the `clinic_wins`
    columns onto exactly the seed rows a non-stock clinic row shares a key
    with -- the pre-merge snapshot names them, so an appended row is never
    touched. Columns not listed (the id, `editable`) stay CARLOS's. The
    values are the ones the merge's INSERT would have written
    (`written_expr`), so the P7 check can model the write.

    Idempotent: it assigns the same values every time it runs."""
    cols = clinic_wins_columns(entry, dst_cols)
    if not cols:
        return None
    if not archive_schema:
        raise ValueError("{0}: a clinic-wins update needs the pre-merge "
                         "snapshot in the archive schema".format(table))
    sets = ", ".join("d.{0} = {1}".format(
        ident(c), written_expr(entry, c, dst_cols, repaired, archive_schema))
        for c in cols)
    return ("UPDATE `{0}`.`{1}` d JOIN {2} s ON {3} SET {4} WHERE {5}"
            .format(dst_schema, table,
                    clinic_wins_source(table, entry, src_schema,
                                       archive_schema, dst_cols),
                    merge_join(entry, archive_schema, dst_cols), sets,
                    preseed_exists(table, entry, archive_schema)))


def clinic_wins_count_sql(table: str, entry: dict, src_schema: str,
                          dst_schema: str, dst_cols: Dict[str, dict],
                          archive_schema: str) -> str:
    """CARLOS seed rows a clinic-customised row won (one per key): the
    rows `clinic_wins_statement` writes. Counted against the pre-merge
    snapshot, so it means the same before and after the update."""
    return ("SELECT COUNT(*) FROM `{0}`.`{1}` d WHERE {2} AND EXISTS "
            "(SELECT 1 FROM {3} s WHERE {4})".format(
                dst_schema, table,
                preseed_exists(table, entry, archive_schema),
                clinic_wins_source(table, entry, src_schema,
                                   archive_schema, dst_cols),
                merge_join(entry, archive_schema, dst_cols)))


def merge_compared_columns(entry: dict) -> List[str]:
    """Compare copied values, including keys that match under the join's
    collation but differ in case, accents or trailing spaces. The surrogate
    id belongs to CARLOS and archived columns already carry the clinic value."""
    skip = {entry.get("surrogate_pk")}
    skip.update(entry.get("archived_cols") or {})
    return [c for c in entry.get("cols") or () if c not in skip]


def merge_differing_sql(table: str, entry: dict, src_schema: str,
                        dst_schema: str, dst_cols: Dict[str, dict],
                        archive_schema: str,
                        repaired: Optional[set] = None,
                        select: Optional[str] = None) -> Optional[str]:
    """Clinic rows that share a key with a CARLOS seed row and differ from
    the row that is live on that key in any compared column (carlos issue
    #6479 D), or None when there is nothing to compare.

    "Kept CARLOS's row on the shared key" counts every such clinic row,
    and most of them are untouched stock rows identical to CARLOS's: a
    real edit could not be seen in that number. This is the short list
    that can be reviewed. The live row is the comparison, not the
    pre-merge seed: where a clinic-customised status won, its columns are
    the clinic's own and no longer a difference. Values are compared as
    the merge would have written them (`written_expr`), the way the P7
    value checks compare.

    Run after the merge, its backfill and the clinic-wins update. The
    seed rows are told apart from appended ones by the pre-merge
    snapshot."""
    cols = [c for c in merge_compared_columns(entry) if c in dst_cols]
    seeded = preseed_exists(table, entry, archive_schema)
    if not cols or not seeded:
        return None
    join = merge_join(entry, archive_schema, dst_cols)
    same = " AND ".join(
        value_comparison(c, written_expr(entry, c, dst_cols, repaired,
                                         archive_schema), dst_cols[c])
        for c in cols)
    sql = ("SELECT {0} FROM `{1}`.`{2}` s WHERE EXISTS (SELECT 1 FROM "
           "`{3}`.`{2}` d WHERE {4} AND {5}) AND NOT EXISTS (SELECT 1 FROM "
           "`{3}`.`{2}` d WHERE {4} AND {5} AND {6})".format(
               select or "COUNT(*)", src_schema, table, dst_schema, join,
               seeded, same))
    if entry.get("merge_exclude"):
        sql += " AND NOT ({0})".format(entry["merge_exclude"])
    return exact_key_statement(entry, sql)


def merge_differing_projection(entry: dict) -> str:
    """The staging key columns `merge_differing_sql` names rows by: the
    clinic's own values, as the file the clinic reviews should show
    them."""
    renames = entry.get("renames", {})
    return ", ".join("s.{0}".format(ident(renames.get(k, k)))
                     for k in entry["merge_keys"])


def pruned_encounter_form_predicate(dst_schema: str,
                                    alias: str = "s") -> str:
    """Staging-side predicate for the `encounterForm` rows the roles step
    prunes: those whose `form_table` names a table the TARGET does not
    have.

    The definition, not a copy of the outcome: `row_parity` calls this to
    decide which staging rows are allowed to have no target twin, and
    `o19roles` calls the same shape to decide which rows to delete. A row
    the prune missed therefore still fails parity."""
    # an EMPTY alias leaves the column unqualified, which is what a
    # single-table DELETE needs: the multi-table `DELETE e FROM ...`
    # form is ERROR 1046 ("No database selected") when the connection
    # has no default database, and the import's does not.
    col = "{0}.form_table".format(alias) if alias else "form_table"
    return ("{1} IS NOT NULL AND {1} <> '' AND NOT "
            "EXISTS (SELECT 1 FROM information_schema.TABLES t WHERE "
            "t.TABLE_SCHEMA = '{0}' AND CONVERT(t.TABLE_NAME USING utf8mb4) "
            "COLLATE utf8mb4_bin = CONVERT({1} USING utf8mb4) "
            "COLLATE utf8mb4_bin)".format(_sql_str(dst_schema), col))


def pruned_property_predicate(prefixes: Sequence[str],
                              keys: Sequence[str] = (),
                              alias: str = "s") -> str:
    """Predicate for the removed-module `property` rows the roles
    post-step prunes from the target after the merge
    (o19roles.property_prune_statements, same LIKE and equality shapes):
    the reverse parity must not expect their twins.

    `alias` is the side being asked about -- staging (`s`) for the row
    and column parities, the PRE-MERGE SNAPSHOT (`p`) for the merge seed
    claim, where the same prune can remove a CARLOS SEED row and would
    otherwise read as the import having deleted it."""
    parts = ["{1}.`name` LIKE '{0}%'".format(
        _sql_str(p).replace("_", "\\_").replace("%", "\\%"), alias)
        for p in prefixes]
    parts += ["{1}.`name` = '{0}'".format(_sql_str(k), alias)
              for k in keys]
    return " OR ".join(parts) if parts else "FALSE"


INTEGER_TYPES = ("tinyint", "smallint", "mediumint", "int", "integer", "bigint")
NUMERIC_TYPES = INTEGER_TYPES + ("decimal", "numeric", "float", "double", "real")
STRING_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext",
                "longtext", "enum")
#: what the server would accept as a number without coercion; anything
#: else becomes 0 under the non-strict ETL mode, silently. The dot
#: is a bracket class: inside a SQL string literal the server consumes a
#: backslash before the regex engine sees the pattern, so `\.` would
#: match any character
NUMERIC_LITERAL_SQL_RE = ("^[[:space:]]*[-+]?([0-9]+([.][0-9]*)?|"
                          "[.][0-9]+)([eE][-+]?[0-9]+)?[[:space:]]*$")


def coercion_precheck_sql(table: str, entry: dict, src_schema: str,
                          dst_cols: Dict[str, dict],
                          src_cols: Dict[str, dict]) -> List[Tuple[str, str]]:
    """(column, COUNT-sql) pairs for columns that are text in the dump and
    numeric in CARLOS: every non-empty value must parse as a number, or the
    copy would store 0 for it. A non-zero count is a pre-check refusal."""
    out = []
    renames = entry.get("renames", {})
    for c in entry.get("cols", []):
        d = dst_cols.get(c)
        s = src_col(src_cols, renames.get(c, c))
        if not d or not s:
            continue
        if d["type"] in NUMERIC_TYPES and s["type"] in STRING_TYPES:
            if c in entry.get("value_exprs", {}):
                # the manifest already rewrites this column; the refusal
                # names curating one as the remedy, so honour it
                continue
            src_name = renames.get(c, c)
            sql = ("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE s.`{2}` IS NOT "
                   "NULL AND TRIM(s.`{2}`) <> '' AND s.`{2}` NOT REGEXP "
                   "'{3}'".format(src_schema, table, src_name,
                                  NUMERIC_LITERAL_SQL_RE))
            out.append((c, sql))
    return out


def numeric_capacity_precheck_sql(table: str, entry: dict, src_schema: str,
                                 dst_cols: Dict[str, dict],
                                 src_cols: Dict[str, dict], repaired=None,
                                 archive_schema=None) -> List[Tuple[str, str]]:
    """Refuse range/scale loss before a live table or checkpoint changes.

    Display widths such as INT(4) are not ranges. Signedness and DECIMAL
    precision/scale are; compare the transformed source value to those bounds.
    """
    bits = {"tinyint": 8, "smallint": 16, "mediumint": 24,
            "int": 32, "integer": 32, "bigint": 64}
    out = []
    for name in entry.get("cols", []):
        target = dst_cols.get(name)
        source = src_col(src_cols, entry.get("renames", {}).get(name, name))
        if not target or not source or target["type"] not in NUMERIC_TYPES:
            continue
        if name in entry.get("fk_remap", {}) and not archive_schema:
            # Surrogate IDs are checked once their parent map exists. The
            # raw source ID may exceed the target while its mapped ID fits.
            continue
        dtype = target["type"]
        ctype = target.get("column_type", dtype).lower()
        unsigned = "unsigned" in ctype
        scale = None
        if dtype in bits:
            width = bits[dtype]
            lo, hi = (0, 2 ** width - 1) if unsigned else (-2 ** (width - 1), 2 ** (width - 1) - 1)
            scale = 0
        elif dtype in ("decimal", "numeric"):
            match = re.search(r"\((\d+)\s*,\s*(\d+)\)", ctype)
            if not match:
                continue
            precision, scale = map(int, match.groups())
            hi = ("9" * (precision - scale) or "0") + (("." + "9" * scale) if scale else "")
            lo = "0" if unsigned else "-" + hi
        elif dtype in ("float", "double", "real"):
            hi = "3.4028234663852886e38" if dtype == "float" else "1.7976931348623157e308"
            lo = "0" if unsigned else "-" + hi
        else:
            continue
        expr = source_expr(entry, name, repaired, archive_schema)
        predicates = ["{0} < {1}".format(expr, lo), "{0} > {1}".format(expr, hi)]
        if scale is not None:
            predicates.append("{0} <> TRUNCATE({0}, {1})".format(expr, scale))
        elif dtype == "float":
            predicates.append("{0} <> CAST({0} AS FLOAT)".format(expr))
        if dtype in ("float", "double", "real"):
            source_type = source.get("type")
            precision = scale_from_source = None
            if source_type in bits:
                precision, scale_from_source = 65, 0
            elif source_type in ("decimal", "numeric"):
                source_shape = re.search(r"\((\d+)\s*,\s*(\d+)\)", source.get("column_type", ""))
                if source_shape:
                    precision, scale_from_source = map(int, source_shape.groups())
            elif source_type in STRING_TYPES and name not in entry.get("value_exprs", {}):
                precision, scale_from_source = 65, 30
                predicates.extend(["ABS({0} + 0) > 1e35".format(expr),
                                   "({0} + 0 <> 0 AND ABS({0} + 0) < 1e-30)".format(expr)])
            if precision is not None:
                floating = "FLOAT" if dtype == "float" else "DOUBLE"
                predicates.append("CAST(CAST({0} AS {1}) AS DECIMAL({2},{3})) <> CAST({0} AS DECIMAL({2},{3}))"
                                  .format(expr, floating, precision, scale_from_source))
        out.append((name, "SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE {2} IS NOT NULL AND ({3})".format(
            src_schema, table, expr, " OR ".join(predicates))))
    return out


def temporal_capacity_precheck_sql(table: str, entry: dict, src_schema: str,
                                  dst_cols: Dict[str, dict], repaired=None,
                                  archive_schema=None, window=None):
    """Count temporal values the target cannot store without losing information.

    Fractional seconds and a DATETIME's non-midnight time can disappear without
    an INSERT warning. Compare the declared expression to the target conversion
    before writing, rather than normalizing both sides to that narrower type.
    TIMESTAMP also has a server-version-dependent range, unlike DATETIME;
    UNIX_TIMESTAMP tests that server's range without hard-coding a 2038 limit.
    """
    out = []
    for name in entry.get("cols", []):
        info = dst_cols.get(name)
        if not info or info["type"] not in ("date", "datetime", "timestamp", "time"):
            continue
        ctype = info.get("column_type", info["type"]).lower()
        if not re.fullmatch(r"(?:date|datetime|timestamp|time)(?:\([0-6]\))?", ctype):
            raise ValueError("invalid target temporal type metadata")
        ctype = re.sub(r"^timestamp", "datetime", ctype)
        expr = written_expr(entry, name, dst_cols, repaired, archive_schema)
        predicates = ["NOT ({0} <=> CAST({0} AS {1}))".format(expr, ctype)]
        if info["type"] == "timestamp":
            value = "CAST({0} AS DATETIME(6))".format(expr)
            predicates.append("({0} <> CAST('0000-00-00 00:00:00' AS DATETIME(6)) AND UNIX_TIMESTAMP({0}) IS NULL)".format(value))
        clause = "{0} IS NOT NULL AND ({1})".format(expr, " OR ".join(predicates))
        if window:
            clause += " AND s.{0} > {1} AND s.{0} <= {2}".format(ident(entry["chunk_by"]), *window)
        out.append((name, "SELECT COUNT(*) FROM {0}.{1} s WHERE {2}".format(
            ident(src_schema), ident(table), clause)))
    return out


def idmap_statements(table: str, entry: dict, src_schema: str,
                     dst_schema: str, archive_schema: str,
                     dst_cols: Optional[Dict[str, dict]] = None) -> List[str]:
    """old->new surrogate id map for a merged table. Every source row is
    paired with its target row on the natural key; rows that SHARE a
    natural key (twins) are paired in id order on both sides
    (ROW_NUMBER), so the second twin maps to the second appended row
    instead of both collapsing onto the first. Rebuilt deterministically;
    empty list for tables without a surrogate PK."""
    pk = entry.get("surrogate_pk")
    if not pk:
        return []
    name = idmap_table(table)
    join = merge_join(entry, archive_schema, dst_cols)

    def build(scratch: str) -> List[str]:
        return [
            "CREATE TABLE `{0}`.`{1}` (old_id BIGINT NOT NULL PRIMARY KEY, "
            "new_id BIGINT NOT NULL)".format(archive_schema, scratch),
            # twin n maps to target twin n; a surplus source twin (its key was
            # already satisfied by a CARLOS seed, so the anti-join appended
            # nothing for it) falls back to the target's first row for that key
            # — every source id a child references gets a deterministic map
            # The SOURCE side partitions by the expressions the insert
            # stores, not by the raw columns: a key rewritten by value_exprs,
            # a zero-date NULLIF, an enum fallback or an fk_remap puts two
            # source rows in different partitions while the target holds them
            # as one — and both would then map to the same new id.
            "INSERT INTO `{0}`.`{1}` (old_id, new_id) SELECT s.`{2}`, "
            "COALESCE(d.`{2}`, d1.`{2}`) "
            "FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY {9} ORDER BY "
            "s.`{2}`) AS rn FROM `{4}`.`{5}` s) s LEFT JOIN (SELECT *, "
            "ROW_NUMBER() OVER (PARTITION BY {3} ORDER BY `{2}`) AS rn FROM "
            "`{6}`.`{5}`) d ON "
            "{7} AND s.rn = d.rn LEFT JOIN (SELECT *, ROW_NUMBER() OVER "
            "(PARTITION BY {3} ORDER BY `{2}`) AS rn FROM `{6}`.`{5}`) d1 "
            "ON {8} AND d1.rn = 1 WHERE COALESCE(d.`{2}`, d1.`{2}`) IS NOT "
            "NULL".format(
                archive_schema, scratch, pk,
                ", ".join(target_key_columns(entry)),
                src_schema, table, dst_schema, join,
                merge_join(entry, archive_schema, dst_cols, dst_alias="d1"),
                ", ".join(merge_key_exprs(entry, archive_schema, dst_cols))),
        ]
    return rebuild_statements(archive_schema, name, build)


def fk_unmapped_count_sql(table: str, entry: dict, src_schema: str,
                          archive_schema: str) -> List[Tuple[str, str, str]]:
    """(column, parent, COUNT-sql): source rows whose foreign key names an
    id the parent's map does not know — an already-dangling O19
    reference, reported because the copy cannot preserve it.

    What the row ends up holding is `dangling_fk_disposition`, which the
    report prints: this function only counts."""
    out = []
    for col, parent in sorted(entry.get("fk_remap", {}).items()):
        source_name = entry.get("renames", {}).get(col, col)
        out.append((col, parent,
                    "SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE s.`{2}` IS "
                    "NOT NULL AND NOT EXISTS (SELECT 1 FROM `{3}`.`{4}` m "
                    "WHERE m.old_id = s.`{2}`)".format(
                        src_schema, table, source_name, archive_schema,
                        idmap_table(parent))))
    return out


def dangling_fk_disposition(dst_info: dict) -> str:
    """What a row whose foreign key the id map could not resolve actually
    holds afterwards, for the operator's report.

    Three outcomes, and reading them off the same helpers the WRITE uses
    is the point -- a report that described the write from the column's
    nullability alone was wrong for the third:

      * NOT NULL target -- `source_expr` wraps the lookup in
        `IFNULL(lookup, raw)`, so the raw id stays;
      * nullable target -- the lookup's NULL is stored as NULL;
      * nullable target CARLOS maps to a Java primitive -- the NULL then
        meets `sanitize_expr`'s `required_fallback` wrap and the column
        holds the type's zero, not NULL. Saying "set to NULL" here would
        send the operator looking for NULLs that are not there.
    """
    if not dst_info.get("nullable"):
        return "raw id kept — column is NOT NULL"
    fallback = required_fallback(dst_info)
    if fallback is not None:
        return ("stored as {0} — the column is nullable, but CARLOS maps "
                "it to a Java primitive".format(fallback))
    return "set to NULL"


def idmap_changed_count_sql(table: str, archive_schema: str) -> str:
    """Counts the rows a table's id map actually renumbered -- the figure
    the report gives for "ids that had to move"."""
    return ("SELECT COUNT(*) FROM `{0}`.`{1}` WHERE old_id <> new_id"
            .format(archive_schema, idmap_table(table)))


CONSENT_TABLE = "Consent"

#: The application's rule for the ONE consent record that decides, as an
#: ORDER BY (ConsentRecords.DECIDING_FIRST, #3845): any opt-out; then a
#: record the patient confirmed directly over an implied one, even a
#: newer one; then the latest edit, an undated record counting as the
#: oldest; then the higher id. The import must keep the record the
#: application would have chosen, so this is that rule and not a
#: judgement of its own.
CONSENT_LIVE_ORDER = ("`optout` DESC, `explicit` DESC, "
                      "(`edit_date` IS NULL), `edit_date` DESC, `id` DESC")


def consent_live_table() -> str:
    """Name of the archive-schema helper holding, for every staged
    Consent row, the `deleted` flag the copy stores for it."""
    return CONSENT_TABLE + "__live"


def consent_live_ranked(entry: dict) -> bool:
    """Whether this manifest entry's copy reads `deleted` from the
    helper. False for a manifest generated before the ruling existed
    (no `deleted` in cols, no expression). etl_precheck_problems refuses
    such an entry before the first write: copied without the rule, a
    consent deleted in OSCAR 19 arrives live and one with no recorded
    decision arrives as an opt-in."""
    expr = entry.get("value_exprs", {}).get("deleted", "")
    return ("deleted" in entry.get("cols", [])
            and ident(consent_live_table()) in expr)


#: Why the import stored something other than what the clinic's row
#: held -- the one-live-consent migration uses the same words in
#: `Consent_migration_audit`, so one vocabulary describes either change. A row
#: that is both carries both, comma-separated in this order.
CONSENT_NULL_FLAG = "null_flag"
CONSENT_DUPLICATE = "duplicate_retired"


def consent_source_col(src_cols: Dict[str, dict], name: str
                       ) -> Optional[str]:
    """`s.<column>` in the DUMP's own spelling (MySQL folds the case of
    a column name), or None when this dump has no such column."""
    real = [c for c in src_cols if c.lower() == name.lower()]
    return "s.{0}".format(ident(real[0])) if real else None


def consent_source_live(src_cols: Dict[str, dict],
                        decided: bool = True) -> str:
    """Predicate over the staging alias `s`: the row is live in the
    clinic's data. A NULL `deleted` never matched the application's
    live-row queries, so it is not live here either; a dump whose
    Consent has no `deleted` column at all predates soft deletion and
    every row in it is live. `decided` also requires a recorded
    decision: a live row with a NULL optout reads as neither answer and
    is retired rather than ranked."""
    deleted = consent_source_col(src_cols, "deleted")
    parts = ["{0} <=> 0".format(deleted)] if deleted else []
    if decided:
        optout = consent_source_col(src_cols, "optout")
        parts.append("{0} IS NOT NULL".format(optout) if optout else "0 = 1")
    return "({0})".format(" AND ".join(parts) or "1 = 1")


def consent_null_flag(src_cols: Dict[str, dict]) -> str:
    """Predicate over the staging alias `s`: one of the three flags of the row is empty."""
    flags = [consent_source_col(src_cols, c) for c in ("explicit", "optout", "deleted")]
    if flags[1] is None:
        return "1 = 1"   # no source decision exists at this patch level
    return " OR ".join("{0} IS NULL".format(f) for f in flags if f)


def consent_live_statements(entry: dict, src_schema: str,
                            archive_schema: str,
                            dst_cols: Dict[str, dict],
                            src_cols: Dict[str, dict]) -> List[str]:
    """Build `<archive>.Consent__live`: one row per staged Consent row,
    `deleted` being what the copy stores.

    CARLOS allows one live row per patient and consent type
    (uq_consent_live_type). Among the clinic's live rows for one pair
    the first by `CONSENT_LIVE_ORDER` stays live and the others are
    retired -- marked, never dropped. Rows already deleted stay deleted
    and are not ranked; rows missing the patient or the type are not
    grouped, because the key does not constrain them either.

    Ranked on the expressions the copy STORES, not on the raw columns:
    two OSCAR 19 consent types can merge onto one CARLOS type, and the
    key sees the mapped id. A zero edit date is stored as NULL, which
    is how it comes to count as undated.

    It is also the record of what the import changed. `prior_explicit`,
    `prior_optout` and `prior_deleted` are the three flags as the
    clinic's row held them (NULL where it held NULL, and where this
    dump has no such column), and `reason` says why the stored row
    differs: `null_flag`, `duplicate_retired`, both, or NULL when the
    flags arrived as they were. What a person recorded can always be
    told from what the import filled in.

    A table rather than an expression in the copy, because P7 rebuilds
    the copy's expressions inside a WHERE and a window function cannot
    appear there."""
    def stored(col: str, absent: str) -> str:
        if col not in entry["cols"]:
            return absent     # not in this dump: the target's default
        return written_expr(entry, col, dst_cols, None, archive_schema)

    flags = [consent_source_col(src_cols, c)
             for c in ("explicit", "optout", "deleted")]
    null_flag = consent_null_flag(src_cols)
    name = consent_live_table()

    def build(scratch: str) -> List[str]:
        return [
            "CREATE TABLE `{0}`.`{1}` (`id` INT NOT NULL PRIMARY KEY, "
            "`deleted` TINYINT(1) NOT NULL, `prior_explicit` TINYINT(1) "
            "NULL, `prior_optout` TINYINT(1) NULL, `prior_deleted` "
            "TINYINT(1) NULL, `reason` VARCHAR(32) NULL)".format(
                archive_schema, scratch),
            "INSERT INTO `{0}`.`{1}` (`id`, `deleted`, `prior_explicit`, "
            "`prior_optout`, `prior_deleted`, `reason`) SELECT `id`, "
            "CASE WHEN `live` = 0 OR `surplus` = 1 THEN 1 ELSE 0 END, "
            "`prior_explicit`, `prior_optout`, `prior_deleted`, "
            "CASE WHEN `null_flag` = 1 AND `surplus` = 1 THEN '{12},{13}' "
            "WHEN `null_flag` = 1 THEN '{12}' WHEN `surplus` = 1 THEN "
            "'{13}' END FROM (SELECT *, (`live` = 1 AND `demographic_no` "
            "IS NOT NULL AND `consent_type_id` IS NOT NULL AND `rn` > 1) "
            "AS `surplus` FROM (SELECT *, ROW_NUMBER() OVER (PARTITION "
            "BY `live`, `demographic_no`, `consent_type_id` ORDER BY "
            "{2}) AS `rn` FROM (SELECT {3} AS `id`, {4} AS `live`, {5} "
            "AS `demographic_no`, {6} AS `consent_type_id`, {7} AS "
            "`optout`, {8} AS `explicit`, {9} AS `edit_date`, {14} AS "
            "`prior_explicit`, {15} AS `prior_optout`, {16} AS "
            "`prior_deleted`, ({17}) AS `null_flag` FROM "
            "`{10}`.`{11}` s) k) numbered) ranked".format(
                archive_schema, scratch, CONSENT_LIVE_ORDER,
                source_expr(entry, "id"),
                consent_source_live(src_cols),
                stored("demographic_no", "NULL"),
                stored("consent_type_id", "NULL"),
                stored("optout", "1"), stored("explicit", "0"),
                stored("edit_date", "NULL"),
                src_schema, CONSENT_TABLE,
                CONSENT_NULL_FLAG, CONSENT_DUPLICATE,
                flags[0] or "NULL", flags[1] or "NULL",
                flags[2] or "NULL", null_flag),
        ]
    return rebuild_statements(archive_schema, name, build)


def consent_live_coverage_sql(src_schema: str, archive_schema: str) -> str:
    """Counts the staged Consent rows the helper has no row for, plus
    the helper rows that answer to no staged row. Anything but 0 means
    the helper does not describe the dump the copy is about to read
    (`id` is the helper's primary key, so there is never more than
    one)."""
    return ("SELECT (SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE NOT EXISTS "
            "(SELECT 1 FROM `{2}`.`{3}` r WHERE r.`id` = s.`id`)) + "
            "(SELECT COUNT(*) FROM `{2}`.`{3}` r WHERE NOT EXISTS "
            "(SELECT 1 FROM `{0}`.`{1}` s WHERE s.`id` = r.`id`))".format(
                src_schema, CONSENT_TABLE, archive_schema,
                consent_live_table()))


def consent_live_count_sql(src_schema: str, archive_schema: str,
                           src_cols: Dict[str, dict]
                           ) -> List[Tuple[str, str]]:
    """(what, COUNT-sql) for everything the import stores differently
    from the clinic's row, and for the rows that stay deleted. Counts
    only -- a consent row names a patient. "changed" is every row the
    helper records a reason for, whichever flag it was.

    The three that read `deleted` are absent for a dump that has no
    such column: there is nothing they could count."""
    table = "`{0}`.`{1}` s".format(src_schema, CONSENT_TABLE)
    optout = consent_source_col(src_cols, "optout") or "NULL"
    out = [
        ("duplicate",
         "SELECT COUNT(*) FROM {0} JOIN `{1}`.`{2}` r ON "
         "r.`id` = s.`id` WHERE r.`deleted` = 1 AND {3}".format(
             table, archive_schema, consent_live_table(),
             consent_source_live(src_cols))),
        ("undecided",
         "SELECT COUNT(*) FROM {0} WHERE {1} IS NULL "
         "AND {2}".format(
             table, optout, consent_source_live(src_cols, decided=False))),
    ]
    out.append(
        ("changed",
         "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE `reason` IS NOT "
         "NULL".format(archive_schema, consent_live_table())))
    deleted = consent_source_col(src_cols, "deleted")
    if deleted:
        out += [
            ("null_deleted",
             "SELECT COUNT(*) FROM {0} WHERE {1} IS NULL".format(
                 table, deleted)),
            ("not_live_undecided",
             "SELECT COUNT(*) FROM {0} WHERE {1} IS NULL AND "
             "NOT ({2} <=> 0)".format(table, optout, deleted)),
            ("legacy_deleted",
             "SELECT COUNT(*) FROM {0} WHERE {1} <> 0".format(
                 table, deleted)),
        ]
    return out


def consent_live_duplicates_sql(dst_schema: str) -> str:
    """Counts the (patient, consent type) pairs holding MORE than one
    live row on the target. Copy keeps UNIQUE_CHECKS enabled and also
    verifies this invariant explicitly rather than assuming it holds."""
    return ("SELECT COUNT(*) FROM (SELECT 1 FROM `{0}`.`{1}` WHERE "
            "`deleted` = 0 AND `demographic_no` IS NOT NULL AND "
            "`consent_type_id` IS NOT NULL GROUP BY `demographic_no`, "
            "`consent_type_id` HAVING COUNT(*) > 1) pairs"
            .format(dst_schema, CONSENT_TABLE))


def window_delete_statement(table: str, entry: dict, dst_schema: str,
                            window: Tuple[int, int]) -> str:
    """Clear one PK window on the target before re-copying it: a resumed
    chunked copy re-runs the first unconfirmed window, which may already
    hold rows if the crash landed between the insert and its checkpoint."""
    return ("DELETE FROM `{0}`.`{1}` WHERE `{2}` > {3} AND `{2}` <= {4}"
            .format(dst_schema, table, entry["chunk_by"],
                    window[0], window[1]))


def etl_order(tables: Dict[str, dict]) -> List[str]:
    """Manifest tables in name order, except that a table named as an
    fk_remap parent always precedes the child that reads its id map."""
    order: List[str] = []
    seen = set()
    stack = set()

    def visit(name: str) -> None:
        if name in seen or name not in tables:
            return
        if name in stack:
            return  # curation cycle — leave name order to decide
        stack.add(name)
        for parent in sorted(set(tables[name].get("fk_remap", {}).values())):
            visit(parent)
        stack.discard(name)
        seen.add(name)
        order.append(name)

    for name in sorted(tables):
        visit(name)
    return order


#: Prefix for the copies that keep OSCAR 19 data inside the LIVE CARLOS
#: schema when the schema has no home for it: a table CARLOS does not have
#: arrives as `import_archived_<table>`, so nothing the dump carried is
#: reachable only from a schema the nightly backup does not dump and
#: `--cleanup` is free to drop.
#:
#: 16 characters onto the longest archived table name (37) is 53, and the
#: swap suffixes below take it to 58 -- inside MySQL's 64-character
#: identifier limit. `o19_archive` still gets its own untouched copy; this
#: is a second home, not a replacement for it.
ARCHIVED_PREFIX = "import_archived_"


def archived_table(table: str) -> str:
    """The live-schema name under which `table` is preserved."""
    return ARCHIVED_PREFIX + table


#: Suffixes for the build-aside swap below. Short on purpose: the longest
#: archived table name is 37 characters and the longest shadow suffix is
#: `__unknown_cols`, so `<37>__unknown_cols__old` is 56 -- comfortably
#: inside MySQL's 64-character identifier limit, which `__superseded`
#: would have sat exactly on.
REBUILD_NEW = "__new"
REBUILD_OLD = "__old"

#: Every suffix this tool appends to a table name before the rebuild
#: suffixes go on. `<table>__unknown_cols__new` is the longest identifier
#: it constructs; a manifest test measures the margin against the real
#: table names, and `oversized_preserved_names` bounds the ones a dump
#: brings.
SHADOW_SUFFIXES = ("", "__dropped", "__unknown_cols", "__idmap",
                   "__preseed", "__live", "__filenames")


def rebuild_statements(archive_schema: str, final: str,
                       build: Callable[[str], List[str]]) -> List[str]:
    """Rebuild `archive_schema`.`final` without it ever ceasing to exist.

    The obvious shape -- DROP the old copy, then CREATE and fill a new one
    -- leaves nothing at all if anything between the DROP and the INSERT
    fails, and that is a table holding the clinic's only copy of records
    CARLOS has no home for. The ETL ledger makes it recoverable while
    staging survives, but `--cleanup` drops staging, so "recoverable" has
    an expiry date.

    So: build beside it, then swap atomically. `RENAME TABLE a TO b, c TO
    a` needs both sides to exist, which is what the CREATE ... IF NOT
    EXISTS immediately before it guarantees; the leftover `__old` is only
    ever the superseded copy, because the rename is atomic and there is
    no state in which it holds the sole one.

    `build` receives the scratch name and returns the statements that
    create and fill a table under it -- LIKE + INSERT for a whole-table
    archive, a single CREATE ... AS SELECT for a shadow capture.
    """
    new = ident(final + REBUILD_NEW)
    old = ident(final + REBUILD_OLD)
    live = ident(final)
    return (
        # our own scratch names, never the live copy: a leftover `__new`
        # is a failed build, a leftover `__old` a swap that landed but
        # whose cleanup did not
        ["DROP TABLE IF EXISTS `{0}`.{1}".format(archive_schema, new),
         "DROP TABLE IF EXISTS `{0}`.{1}".format(archive_schema, old)]
        + build(final + REBUILD_NEW)
        + ["CREATE TABLE IF NOT EXISTS `{0}`.{1} LIKE `{0}`.{2}".format(
            archive_schema, live, new),
           "RENAME TABLE `{0}`.{1} TO `{0}`.{2}, `{0}`.{3} TO `{0}`.{1}"
           .format(archive_schema, live, old, new),
           "DROP TABLE IF EXISTS `{0}`.{1}".format(archive_schema, old)])


def archive_statements(table: str, src_schema: str,
                       archive_schema: str,
                       dest_table: Optional[str] = None,
                       where: Optional[str] = None) -> List[str]:
    # unknown (unclassified) tables reach here under the dump's own
    # names: quoted, never trusted
    """DROP/CREATE/INSERT that copy one staging table verbatim into
    `archive_schema`, under `dest_table` when it differs from the source
    name.

    Used for the tables CARLOS has no home for (removed modules, dropped
    columns, the OSCAR 19 token tables) and for unclassified tables the
    dump carries under names this tool never chose -- hence `ident`,
    which doubles an embedded backtick rather than trusting the name.

    Called twice per preserved table: once into `o19_archive` under the
    source name (the verification copy), once into the live schema under
    `import_archived_<table>` (the copy the clinic keeps and the nightly
    backup dumps). `where` limits the rows (alias s)."""
    src = ident(table)
    dest = dest_table or table

    def build(scratch: str) -> List[str]:
        name = ident(scratch)
        return [
            "CREATE TABLE `{0}`.{1} LIKE `{2}`.{3}".format(
                archive_schema, name, src_schema, src),
            "INSERT INTO `{0}`.{1} SELECT * FROM `{2}`.{3}".format(
                archive_schema, name, src_schema, src)
            + (" s WHERE " + where if where else ""),
        ]
    return rebuild_statements(archive_schema, dest, build)


def preserve_statements(table: str, src_schema: str, archive_schema: str,
                        dst_schema: str, where: Optional[str] = None) -> List[str]:
    """Both copies of one preserved table: `o19_archive`.`<table>` and
    `<target>`.`import_archived_<table>`.

    Ordered archive-first on purpose. Each half is its own build-aside
    swap, so neither is ever absent while it is the only copy; running
    the archive half first means the live twin is built while a second
    copy already exists outside staging."""
    return (archive_statements(table, src_schema, archive_schema, where=where)
            + archive_statements(table, src_schema, dst_schema,
                                 archived_table(table), where))


def _context_cols(entry: dict) -> List[str]:
    """The row-identifying columns a shadow capture carries alongside the
    captured values (the chunk PK, else the first mapped columns)."""
    if entry.get("chunk_by"):
        return [entry["chunk_by"]]
    return [c for c in entry["cols"][:3]]


def shadow_statements(table: str, entry: dict, src_schema: str,
                      archive_schema: str,
                      src_cols: Dict[str, dict],
                      notes: Optional[List[str]] = None) -> List[str]:
    """Capture dropped-column values (+ the row's PK context) into
    o19_archive.<table>__dropped, only for rows with non-default data.

    The VERIFICATION copy, no longer the only one: requirement B puts
    every dropped column on the live table as `import_archived_<col>`,
    with the source type and every row. This capture is kept because the
    o19_archive schema is what the clinic's CSV export is rendered from,
    and because its `nondefault` predicate is the record of which rows
    the curation call was actually about.

    Reads the manifest's own view of the table, never the entry the
    archived columns were folded into -- otherwise a preserved column
    stops being "dropped" the moment it is preserved.

    A dropped column this dump does not carry (lower patch level) is
    skipped WITH a note; the remaining dropped columns are still
    captured — never the whole table silently."""
    dropped = dict(entry.get("dropped", {}))
    if not dropped:
        return []
    # case-folded for the same reason archived_column_plan folds: a dump
    # that spells the column differently HAS it, and reporting it absent
    # would drop it from the capture
    have = {c.lower() for c in src_cols}
    absent = sorted(c for c in dropped if c.lower() not in have)
    for c in absent:
        dropped.pop(c)
        if notes is not None:
            notes.append("{0}.{1}: dropped column absent from this dump — "
                         "nothing to capture".format(table, c))
    if not dropped:
        return []
    # context columns under their STAGED (source) names: a renamed column
    # such as `isactive` -> `isActive` must be read as the dump spells it
    # or it silently drops out of the capture
    renames = entry.get("renames", {})
    # resolved through the dump's own spelling, like the captured columns
    # above and like unknown_column_shadow_statements: a context column
    # the dump cases differently is still THERE, and dropping it would
    # leave the captured values with nothing to join back to
    lower = {c.lower(): c for c in src_cols}
    context = [lower[renames.get(c, c).lower()]
               for c in _context_cols(entry)
               if renames.get(c, c).lower() in lower]
    select_cols = list(dict.fromkeys(context + sorted(dropped)))
    predicate = " OR ".join(
        "({0})".format(d["nondefault"]) for d in dropped.values())
    shadow = "{0}__dropped".format(table)
    cols = ", ".join("s.`{0}`".format(c) for c in select_cols)

    def build(scratch: str) -> List[str]:
        return ["CREATE TABLE `{0}`.{1} AS SELECT {2} FROM `{3}`.`{4}` s "
                "WHERE {5}".format(archive_schema, ident(scratch), cols,
                                   src_schema, table, predicate)]
    return rebuild_statements(archive_schema, shadow, build)


#: integer types by range, for adaptive_type_refusal. MySQL's display
#: width (`int(11)`) is not part of the range and is ignored.
ADAPTIVE_INT_RANK = {"tinyint": 1, "smallint": 2, "mediumint": 3,
                     "int": 4, "integer": 4, "bigint": 5}
#: character types, measured by what they declare (ADAPTIVE_LOB_BYTES for
#: the four TEXT types, the declared length for CHAR and VARCHAR)
ADAPTIVE_TEXT_TYPES = ("char", "varchar", "tinytext", "text", "mediumtext",
                       "longtext")
#: byte-string types, the same way
ADAPTIVE_BINARY_TYPES = ("binary", "varbinary", "tinyblob", "blob",
                         "mediumblob", "longblob")
#: the byte capacity of the string types declared without a length
ADAPTIVE_LOB_BYTES = {"tinytext": 255, "text": 65535,
                      "mediumtext": 16777215, "longtext": 4294967295,
                      "tinyblob": 255, "blob": 65535,
                      "mediumblob": 16777215, "longblob": 4294967295}
#: the most bytes one character takes in utf8mb4, CARLOS's character set
ADAPTIVE_MAX_CHAR_BYTES = 4
#: source character sets whose bytes ARE utf8mb4's, with the most bytes
#: one of their characters takes. Any other (latin1, and an unreported
#: one) is counted at ADAPTIVE_MAX_CHAR_BYTES for each byte it stores: a
#: latin1 byte can become three in utf8mb4.
ADAPTIVE_UTF8_CHARSETS = {"utf8mb4": 4, "utf8mb3": 3, "utf8": 3}
#: the character set CARLOS declares every text column the adaptive rule
#: fills in (its physical schema contract; CARLOS's manifest integrity
#: test holds every adaptive text ruling to it). _text_capacity counts a
#: TEXT's bytes in it, and it stores any character of any source as it
#: was, so P4 refuses a target that declares such a column in another
#: (adaptive_target_refusal).
ADAPTIVE_TARGET_CHARSET = "utf8mb4"
#: the types whose zero value (`0000-00-00`) the copy stores as NULL when
#: CARLOS's column is nullable (sanitize_expr), so adaptive_value_refusal
#: keeps them on the archive path there
ADAPTIVE_ZERO_DATE_TYPES = ("date", "datetime", "timestamp")


def printable(text):
    """`text` with every control or format character written as an escape
    (`\\n`, `\\x1b`, `\\u2028`) and everything else as it is.

    A name or declaration read from a dump reaches the report, the ledger
    and the terminal through this, so it can neither start a line of its
    own there nor reach the terminal as a control sequence. An ENUM
    member may hold any character at all."""
    out = []
    for ch in str(text):
        if ch.isprintable():
            out.append(ch)
        elif ch in "\n\r\t":
            out.append({"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch])
        elif ord(ch) < 0x100:
            out.append("\\x{0:02x}".format(ord(ch)))
        elif ord(ch) < 0x10000:
            out.append("\\u{0:04x}".format(ord(ch)))
        else:
            out.append("\\U{0:08x}".format(ord(ch)))
    return "".join(out)


def _value_members(text):
    """The members of an ENUM or SET declaration's `('a','b')`, each
    exactly as stored -- case, inner spaces and all -- whether written the
    way information_schema's COLUMN_TYPE quotes it (`''` for a quote,
    `\\\\` for a backslash) or in DDL (`enum('a', "b")`). None when the
    list is not one this can read.

    The members are values: two declarations hold the same ones only when
    every member matches character for character, so nothing here may
    fold case or squeeze a space (`'Not Set'` is not `'NotSet'`)."""
    text = text.strip()
    if len(text) < 2 or text[0] != "(" or text[-1] != ")":
        return None
    members, i, end = [], 1, len(text) - 1
    while True:
        while i < end and text[i].isspace():
            i += 1
        if i >= end or text[i] not in "'\"":
            return None
        quote, i, member = text[i], i + 1, []
        while True:
            if i >= end:
                return None
            ch = text[i]
            if ch == "\\":
                # COLUMN_TYPE writes a backslash as `\\`; DDL may escape a
                # quote. Any other escape is not read: no guessing at data.
                if i + 1 >= end or text[i + 1] not in "\\'\"":
                    return None
                member.append(text[i + 1])
                i += 2
            elif ch == quote:
                if i + 1 < end and text[i + 1] == quote:
                    member.append(quote)
                    i += 2
                else:
                    i += 1
                    break
            else:
                member.append(ch)
                i += 1
        members.append("".join(member))
        while i < end and text[i].isspace():
            i += 1
        if i == end:
            break
        if text[i] != ",":
            return None
        i += 1
    return members


def _value_list(text):
    """The `('a','b')` of an ENUM or SET declaration in one spelling: its
    members (_value_members) quoted the way information_schema's
    COLUMN_TYPE quotes them, with nothing between them. None when the
    list is not one this can read."""
    members = _value_members(text)
    if members is None:
        return None
    return "(" + ",".join("'" + m.replace("\\", "\\\\").replace("'", "''") + "'"
                          for m in members) + ")"


def _type_parts(column_type):
    """(base, the rest, unsigned) of an information_schema COLUMN_TYPE,
    lower-cased: `int(10) unsigned` -> ('int', '(10)', True). ZEROFILL
    is unsigned, as the server spells it (`int(11) unsigned zerofill`).

    An ENUM or SET keeps its value list as data (_value_list): a list
    that cannot be read stays exactly as written, so it matches only the
    same text."""
    raw = str(column_type or "").strip()
    first = raw.split("(", 1)[0].split()
    head = first[0].lower() if first else ""
    if head in ("enum", "set"):
        listed = _value_list(raw[len(head):])
        return head, raw[len(head):] if listed is None else listed, False
    text = " ".join(raw.split()).lower()
    rest = text[len(head):]
    words = rest.split()
    unsigned = "unsigned" in words or "zerofill" in words
    rest = rest.replace("zerofill", "").replace("unsigned", "")
    return head, "".join(rest.split()), unsigned


def _shown_type(column_type):
    """A declaration as the refusal reasons, the run report and the
    ledger's text show it: on one line with its words single-spaced, a
    control character written as its escape (printable). An ENUM or SET
    is shown by its kind and how many members it lists, never by them:
    its members can be values (o19debug.declared_type keeps them out of
    the trace for the same reason), and this text reaches the console,
    report.txt and the preflight's printed report. The declarations
    themselves are recorded in adaptation-ledger.json, which is
    root-only."""
    base, _rest, _unsigned = _type_parts(column_type)
    if base in ("enum", "set"):
        members = _value_members(str(column_type or "").strip()[len(base):])
        if members is None:
            return base + " (a member list this cannot read)"
        return "{0} ({1} member{2})".format(
            base, len(members), "" if len(members) == 1 else "s")
    return printable(" ".join(str(column_type).split()))


def _declared_length(rest):
    """N of a `(N)` declaration, or None."""
    if len(rest) > 2 and rest[0] == "(" and rest[-1] == ")" \
            and rest[1:-1].isdigit():
        return int(rest[1:-1])
    return None


def _a(type_text):
    """A declared type with its article, as the refusal reasons say it."""
    return ("an " if type_text[:1].lower() in "aeiou" else "a ") + type_text


def _text_capacity(base, length, charset):
    """(most characters, most bytes once in utf8mb4) a value of a text
    declaration can carry; either is None when the declaration does not
    say. A TEXT stores bytes, so it can hold as many characters as bytes."""
    per_char = ADAPTIVE_UTF8_CHARSETS.get(str(charset or "").lower())
    if base in ("char", "varchar"):
        if length is None:
            return None, None
        return length, length * (per_char or ADAPTIVE_MAX_CHAR_BYTES)
    size = ADAPTIVE_LOB_BYTES[base]
    return size, size * (1 if per_char else ADAPTIVE_MAX_CHAR_BYTES)


def adaptive_type_refusal(source_type, carlos_type, source_charset=None):
    """Why a source column declared `source_type` (its text stored in
    `source_charset`) cannot fill a CARLOS column declared `carlos_type`
    with every value arriving unchanged; None when it can.

    The adaptive rule copies a column the manifest never mapped, so it is
    decided from the declarations alone, before a row is read, and it
    takes only a column whose every possible value fits:

    * the same declaration, for any type but text and bytes (below);
    * an integer into an integer that holds its whole range;
    * text into text that holds as many characters -- CHAR only from
      CHAR, since it drops the trailing spaces the others keep -- or,
      for the TEXT types, as many bytes once in utf8mb4, a character set
      other than utf8/utf8mb4 counted at four bytes for each it stores;
    * bytes into bytes that hold as many (BINARY only from the same
      BINARY: it pads a shorter value).

    So no copied column can meet the width check's refusal, which no
    --accept clears: a column that might is not copied but archived as it
    was before this rule, and what this returns is what the preflight,
    the adaptation ledger and the report say about it. Names and types
    only: it never sees a value.

    A deliberate copy lives in o19_preflight.py, which may not import
    this module; tests/test_sql_escape_contract.py holds the two to the
    same answers."""
    s_base, s_rest, s_unsigned = _type_parts(source_type)
    t_base, t_rest, t_unsigned = _type_parts(carlos_type)
    if not s_base:
        return "the dump does not report its type"
    if not t_base:
        return "the manifest records no type for CARLOS's column"
    source = _shown_type(source_type)
    carlos = _shown_type(carlos_type)
    wider = "{0} can hold values CARLOS's {1} cannot".format(_a(source), carlos)
    if s_base in ADAPTIVE_INT_RANK and t_base in ADAPTIVE_INT_RANK:
        s_rank, t_rank = ADAPTIVE_INT_RANK[s_base], ADAPTIVE_INT_RANK[t_base]
        if s_unsigned and not t_unsigned:
            # an unsigned value needs the next type up to stay positive
            fits = t_rank > s_rank
        else:
            # a negative value has nowhere to go in an unsigned column
            fits = t_rank >= s_rank and not (t_unsigned and not s_unsigned)
        return None if fits else wider
    s_len, t_len = _declared_length(s_rest), _declared_length(t_rest)
    if s_base in ADAPTIVE_TEXT_TYPES and t_base in ADAPTIVE_TEXT_TYPES:
        if t_base == "char" and s_base != "char":
            return ("CARLOS's {0} drops the trailing spaces {1} keeps"
                    .format(carlos, _a(source)))
        chars, octets = _text_capacity(s_base, s_len, source_charset)
        if t_base in ("char", "varchar"):
            fits = None not in (chars, t_len) and chars <= t_len
        else:
            fits = octets is not None and octets <= ADAPTIVE_LOB_BYTES[t_base]
            if not fits and s_base not in ("char", "varchar"):
                # what decided it is the character set, so say which
                return ("{0} in {1} can hold values CARLOS's {2} cannot "
                        "once in utf8mb4".format(
                            _a(source), source_charset or "an unreported "
                            "character set", carlos))
        return None if fits else wider
    if s_base in ADAPTIVE_BINARY_TYPES and t_base in ADAPTIVE_BINARY_TYPES:
        if t_base == "binary":
            if (s_base, s_len) == ("binary", t_len):
                return None
            if s_base == "binary" and None not in (s_len, t_len) \
                    and s_len > t_len:
                return wider
            return ("CARLOS's {0} would pad {1} value to its own length"
                    .format(carlos, _a(source)))
        size = (s_len if s_base in ("binary", "varbinary")
                else ADAPTIVE_LOB_BYTES[s_base])
        limit = t_len if t_base == "varbinary" else ADAPTIVE_LOB_BYTES[t_base]
        fits = None not in (size, limit) and size <= limit
        return None if fits else wider
    if (s_base, s_rest, s_unsigned) == (t_base, t_rest, t_unsigned):
        return None
    if s_base in ("enum", "set") and s_base == t_base:
        # shown by kind and count, never by member (_shown_type), so this
        # says what the rule asks of the members, not which one differs
        return ("{0} is copied only into one that lists the same members "
                "in the same order, each spelled the same, and CARLOS's "
                "{1} does not".format(_a(source), carlos))
    return "{0} value would be converted to fit CARLOS's {1}".format(
        _a(source), carlos)


def adaptive_type_ok(source_type, carlos_type, source_charset=None):
    """Whether a source column can fill a CARLOS column with every value
    arriving unchanged: adaptive_type_refusal has no reason against it."""
    return adaptive_type_refusal(source_type, carlos_type,
                                 source_charset) is None


def adaptive_value_refusal(source_type, carlos_type, source_nullable, rule):
    """Why the copy itself would change a value the source column can
    hold, once its type fits (adaptive_type_refusal); None when it changes
    none. sanitize_expr rewrites two such values:

    * NULL, in a column CARLOS cannot keep one in -- declared NOT NULL, or
      read by its entity as a Java primitive -- becomes the type's zero
      (required_fallback). A source declared NOT NULL holds no NULL; one
      whose nullability the dump does not report is taken to.
    * a zero date (`0000-00-00`) becomes NULL in a nullable DATE,
      DATETIME or TIMESTAMP. OSCAR's MySQL stored one in any such column,
      NOT NULL or not, so no source declaration rules it out.

    Such a column stays on the archive path, where the value is kept as
    the clinic had it. `rule` is the manifest's ruling on CARLOS's column:
    `nullable`, its declaration, and `primitive`, its entity mapping. A
    ruling that does not say is read the way that refuses.

    Copied in o19_preflight.py like adaptive_type_refusal, and held to the
    same answers by tests/test_sql_escape_contract.py."""
    rule = rule if isinstance(rule, dict) else {}
    carlos_nullable = rule.get("nullable")
    primitive = rule.get("primitive") is True
    source = _shown_type(source_type)
    carlos = _shown_type(carlos_type)
    if source_nullable is not False and (carlos_nullable is not True
                                         or primitive):
        held = ("a nullable {0} can hold NULL".format(source)
                if source_nullable else
                "the dump does not say whether its {0} can hold NULL"
                .format(source))
        if primitive:
            why = ("CARLOS reads its {0} as a Java primitive, which cannot"
                   .format(carlos))
        elif carlos_nullable is False:
            why = "CARLOS's {0} NOT NULL cannot".format(carlos)
        else:
            why = ("the manifest does not say whether CARLOS's {0} can"
                   .format(carlos))
        return "{0}, and {1}".format(held, why)
    if (_type_parts(carlos_type)[0] in ADAPTIVE_ZERO_DATE_TYPES
            and carlos_nullable is not False):
        if carlos_nullable:
            return ("{0} can hold a zero date, which the copy stores as "
                    "NULL in CARLOS's nullable {1}".format(_a(source),
                                                          carlos))
        return ("{0} can hold a zero date, which the copy stores as NULL "
                "if CARLOS's {1} is nullable, and the manifest does not say"
                .format(_a(source), carlos))
    return None


def adaptive_decisions(entry: dict, src_cols: Dict[str, dict]
                       ) -> List[dict]:
    """The adaptive rule's decision on every `adaptive` column of one
    manifest entry that this dump carries, matched case-insensitively,
    in CARLOS's spelling:

      column          CARLOS's column, as the manifest names it
      source_column   the dump's spelling of it
      source_type     its declared type (COLUMN_TYPE) in the dump
      source_charset  its character set, for text (None otherwise)
      source_nullable whether the dump declares it nullable (None when
                      the dump does not say)
      carlos_type     CARLOS's declared type, from the manifest
      carlos_nullable whether CARLOS declares its column nullable, from
                      the manifest (None when it does not say)
      carlos_primitive whether CARLOS's entity reads it as a primitive
      origin          the dated OSCAR script CARLOS has it from, or ''
      refusal         None when the copy fills CARLOS's column from it;
                      else why it does not (adaptive_type_refusal, then
                      adaptive_value_refusal), and it stays an unknown
                      column, archived as before

    The manifest generator rules which CARLOS columns may be filled this
    way (generate_manifests.py, "adaptive column mapping"); this decides
    only whether THIS dump has the column, in a declaration whose every
    value arrives as it was. A column the map already reads -- copied,
    renamed from or dropped -- is never also an adaptive one, whatever the
    manifest says, and a table that is not a plain copy takes none. Names
    and declarations only: nothing here reads a row.

    A deliberate copy lives in o19_preflight.py, held to the same answers
    by tests/test_sql_escape_contract.py: the preflight decides from it
    what the operator signs off on, this copy what is written."""
    rules = entry.get("adaptive") or {}
    if not rules:
        return []
    mapped = {c.lower() for c in entry.get("cols", [])}
    mapped.update(entry.get("renames", {}).get(c, c).lower()
                  for c in entry.get("cols", []))
    mapped.update(c.lower() for c in entry.get("dropped", {}))
    plain_copy = entry.get("class", "copy") == "copy"
    lower = {c.lower(): c for c in src_cols}
    out = []
    for col, rule in sorted(rules.items()):
        real = lower.get(col.lower())
        if real is None or col.lower() in mapped:
            continue
        info = src_cols[real] if isinstance(src_cols, dict) else None
        if isinstance(info, dict):
            source_type = info.get("column_type") or ""
            charset = info.get("charset") or None
            nullable = info.get("nullable")
        else:
            source_type, charset, nullable = info or "", None, None
        if nullable not in (True, False):
            nullable = None
        rule = rule if isinstance(rule, dict) else {}
        carlos_type = rule.get("type") or ""
        carlos_nullable = rule.get("nullable")
        if not plain_copy:
            refusal = "the table is not plainly copied"
        else:
            refusal = adaptive_type_refusal(source_type, carlos_type,
                                            charset)
            if refusal is None:
                refusal = adaptive_value_refusal(source_type, carlos_type,
                                                 nullable, rule)
        out.append({
            "column": col, "source_column": real,
            "source_type": source_type, "source_charset": charset,
            "source_nullable": nullable, "carlos_type": carlos_type,
            "carlos_nullable": (carlos_nullable
                                if carlos_nullable in (True, False)
                                else None),
            "carlos_primitive": rule.get("primitive") is True,
            "origin": rule.get("origin") or "", "refusal": refusal})
    return out


def adaptive_columns(entry: dict, src_cols: Dict[str, dict]
                     ) -> List[Tuple[str, str]]:
    """(source spelling, CARLOS column) for every `adaptive` column the
    copy fills from this dump (adaptive_decisions, without a refusal). A
    column left out stays an unknown column and is archived as before."""
    return [(d["source_column"], d["column"])
            for d in adaptive_decisions(entry, src_cols)
            if d["refusal"] is None]


def adaptive_report_lines(table: str, entry: dict,
                          src_cols: Dict[str, dict]) -> List[str]:
    """The run report's account of one table's adaptive columns, written
    before any copy runs and so worded as the plan: each the copy is to
    fill, with both types and the script CARLOS has it from, and each it
    is to leave to the archive path, with why. Names and types only: a
    name is shown through printable, a type through _shown_type, which
    gives an ENUM or SET as its kind and member count, never its members
    (they can be values)."""
    lines = []
    for d in adaptive_decisions(entry, src_cols):
        if d["refusal"] is None:
            lines.append("{0}.{1}: to be filled from the dump's {2} ({3} "
                         "into CARLOS's {4}){5}".format(
                             table, d["column"], printable(d["source_column"]),
                             _shown_type(d["source_type"]),
                             _shown_type(d["carlos_type"]),
                             "; CARLOS has it from {0}".format(
                                 printable(d["origin"]))
                             if d["origin"] else ""))
        else:
            lines.append("{0}.{1}: not to be filled from the dump's {2} "
                         "({3}); to be archived as an unknown column "
                         "instead".format(table, d["column"],
                                          printable(d["source_column"]),
                                          d["refusal"]))
    return lines


def _declared(column_type, nullable, charset=None) -> str:
    """A CARLOS column's declaration as the drift lines and the target
    refusals show it, with the character set when one is given (only
    when it is what differs)."""
    shown = _shown_type(column_type or "") or "no type"
    if charset:
        shown += " CHARACTER SET " + printable(charset)
    if nullable is True:
        return shown + " NULL"
    if nullable is False:
        return shown + " NOT NULL"
    return shown


def adaptive_target_refusal(rule: dict, live: dict) -> Optional[str]:
    """Why THIS target's declaration of a column the adaptive rule fills
    would change a value the dump's column can hold; None when every
    value arrives as it was. `rule` is the column's record in
    effective_entry's ADAPTIVE_ENTRY_KEY map, `live` the target column as
    introspect_columns reads it.

    The rule is decided from the manifest, so the preflight and P4 plan
    the same copy (adaptive_decisions). The copy, though, writes into the
    target as the target declares it: its type and nullability decide
    what sanitize_expr does with a NULL or a zero date, and its character
    set what a character is stored as. A target that is not the schema
    the manifest describes -- a development one, or one altered by hand
    -- can declare the column so that a value would change, the one
    thing the rule exists to rule out. So the target's own declaration
    is put to the same tests: adaptive_type_refusal, then
    adaptive_value_refusal with the target's nullability and the
    manifest's entity mapping (`primitive` is CARLOS's code, not its
    schema). A text column must also be in ADAPTIVE_TARGET_CHARSET, as
    CARLOS declares it, since that is what _text_capacity counted in; one
    whose character set the target does not report is refused too, as a
    server always reports one.

    A generated column is refused whatever its declaration: the server
    computes its value, so the copy cannot write the dump's. MariaDB
    keeps the computed value and answers with warning 1906, which aborts
    P4 only after the rows before it were written."""
    source_type = rule.get("source_type") or ""
    live_type = (live.get("column_type") or "").strip()
    if live.get("generated"):
        return ("this target computes it (a generated column), so no copy "
                "can write the dump's value, and the server would keep "
                "its own")
    if not _type_parts(live_type)[0]:
        return "this target does not report its type"
    reason = adaptive_type_refusal(source_type, live_type,
                                   rule.get("source_charset"))
    if reason is not None:
        return reason
    live_null = live.get("nullable")
    if live_null not in (True, False):
        live_null = rule.get("carlos_nullable")
    reason = adaptive_value_refusal(
        source_type, live_type, rule.get("source_nullable"),
        {"nullable": live_null,
         "primitive": rule.get("carlos_primitive") is True})
    if reason is not None:
        return reason
    if _type_parts(live_type)[0] in ADAPTIVE_TEXT_TYPES:
        charset = str(live.get("charset") or "").lower()
        if charset != ADAPTIVE_TARGET_CHARSET:
            return ("the adaptive rule copies text only into {0}, as CARLOS "
                    "declares it, which stores any character as it was, "
                    "and this target {1}".format(
                        ADAPTIVE_TARGET_CHARSET,
                        "stores it in " + printable(charset) if charset
                        else "does not report its character set"))
    return None


def _target_charset_shown(live: dict) -> Optional[str]:
    """A text target column's character set when it is not the one the
    adaptive rule copies into, for _declared; None otherwise."""
    charset = str(live.get("charset") or "").lower()
    if (_type_parts(live.get("column_type") or "")[0] in ADAPTIVE_TEXT_TYPES
            and charset and charset != ADAPTIVE_TARGET_CHARSET):
        return charset
    return None


def _adaptive_targets(entry: dict, dst_cols: Dict[str, dict]):
    """(CARLOS column, its ADAPTIVE_ENTRY_KEY record, the target column)
    for each column the adaptive rule fills that this target has, in
    column order. One the target lacks is refused by
    etl_precheck_problems' manifest-column check."""
    lower = {c.lower(): c for c in dst_cols}
    for col, rule in sorted((entry.get(o19debug.ADAPTIVE_ENTRY_KEY)
                             or {}).items()):
        live = dst_cols.get(lower.get(col.lower(), col))
        if isinstance(rule, dict) and isinstance(live, dict):
            yield col, rule, live


def adaptive_target_refusals(table: str, entry: dict,
                             dst_cols: Dict[str, dict]) -> List[str]:
    """etl_precheck_problems' lines for the columns the adaptive rule
    fills (effective_entry) that THIS target declares so that a value
    would change, or computes itself (adaptive_target_refusal). P4
    refuses them before its first write rather than copy them otherwise
    than planned: the preflight told the operator each arrives
    unchanged, and moving one to the archive path here would archive a
    column the operator's sign-off never covered."""
    lines = []
    for col, rule, live in _adaptive_targets(entry, dst_cols):
        reason = adaptive_target_refusal(rule, live)
        if reason is None:
            continue
        lines.append(
            "{0}.{1}: the adaptive rule planned to fill it from the dump's "
            "{2} as the manifest declares it, {3}, but this target declares "
            "it {4}: {5}. Import into a CARLOS database at the schema the "
            "installed manifest describes".format(
                table, col, printable(rule.get("source_column") or col),
                _declared(rule.get("carlos_type"),
                          rule.get("carlos_nullable")),
                _declared(live.get("column_type"), live.get("nullable"),
                          _target_charset_shown(live)),
                reason))
    return lines


def adaptive_drift_lines(table: str, entry: dict,
                         dst_cols: Dict[str, dict]) -> List[str]:
    """One line for each column the adaptive rule fills (effective_entry)
    whose declaration on THIS target is not the one the manifest gave the
    rule, but still takes every value unchanged: its type, or a
    nullability the manifest states. The rule is decided from the
    manifest, so a rehearsal plans what a packaged import plans, but the
    copy's sanitizers (sanitize_expr) follow the target. A difference
    that would change a value is not one of these: P4 refuses it before
    its first write (adaptive_target_refusals)."""
    lines = []
    for col, d, live in _adaptive_targets(entry, dst_cols):
        if adaptive_target_refusal(d, live) is not None:
            continue
        manifest_null = d.get("carlos_nullable")
        live_null = live.get("nullable")
        live_type = (live.get("column_type") or "").strip()
        # _type_parts folds the case of the type's words but keeps an
        # ENUM's or SET's members as spelled: `'Yes'` and `'yes'` are two
        # values, so a target that spells one otherwise has drifted.
        type_differs = bool(live_type) and (
            _type_parts(live_type)
            != _type_parts(d.get("carlos_type") or ""))
        null_differs = (manifest_null in (True, False)
                        and live_null in (True, False)
                        and manifest_null != live_null)
        if type_differs or null_differs:
            lines.append(
                "{0}.{1}: this target declares it {2}, not the manifest's "
                "{3}, which the adaptive rule decided from; every value "
                "still arrives unchanged, and the copy writes it as this "
                "target declares it".format(
                    table, col, _declared(live_type, live_null),
                    _declared(d.get("carlos_type"), manifest_null)))
    return lines


def unknown_columns(entry: dict, src_cols: Dict[str, dict]) -> List[str]:
    """Staged columns the manifest neither copies, renames nor lists as
    dropped (vendor-fork additions) — matched case-insensitively.

    An `adaptive` column the copy fills (adaptive_columns) is known: it
    lands in CARLOS's own column rather than in an archive."""
    known = {entry.get("renames", {}).get(c, c).lower()
             for c in entry.get("cols", [])}
    known.update(c.lower() for c in entry.get("dropped", {}))
    known.update(s.lower() for s, _c in adaptive_columns(entry, src_cols))
    known.update(c.lower() for c in entry.get(o19chart.HISTORY, ()))
    return sorted(c for c in src_cols if c.lower() not in known)


def archived_column_plan(entry: dict, src_cols: Dict[str, dict]
                         ) -> List[Tuple[str, str, str]]:
    """(source column, `import_archived_` target, source column type) for
    every column of one staged table that the manifest has no home for.

    Two populations, and neither reached the live schema before:

    * the manifest's curated `dropped` columns -- captured until now only
      as a `__dropped` shadow, and only for rows whose value was
      non-default, joined back by three columns chosen as a row
      identifier with no guarantee they are a key;
    * `unknown_columns` -- the columns a clinic's own fork added, which
      the manifest has never seen.

    A dropped column this dump does not carry is not in the plan (there
    is nothing to preserve); `shadow_statements` reports that case.

    The target keeps the SOURCE type verbatim, character set included
    (`archived_column_type`), which is what makes the copy of it
    lossless: no widening, no truncation, and nothing for
    `sanitize_expr` to correct."""
    # case-insensitively, like `effective_entry` and `unknown_columns`:
    # a dump spelling a dropped column `programno` would otherwise fall
    # out of the plan AND out of unknown_columns (which folds case and so
    # counts it as known), and be preserved nowhere at all. The TARGET
    # name keeps the manifest's spelling so it is stable across dumps;
    # MySQL resolves the source column name case-insensitively either
    # way, so the emitted SQL is unaffected.
    if entry.get("archive_twins") is False:
        # The manifest rules this table's live twins impossible: its
        # definition has no room for another column (see
        # ARCHIVE_TWINS_EXEMPT in overrides_schema.py). Answered HERE
        # rather than at each call site, so the copy, the pre-check
        # probe and both halves of P7 agree by construction -- a check
        # that modelled the exemption differently from the write would
        # prove nothing. The values still reach o19_archive: the
        # `<table>__dropped` shadow for the manifest's curated dropped
        # columns and `<table>__unknown_cols` for a fork's own, each
        # keeping every row whose value is not the column default with
        # the row's identifying columns beside it, and the archive CSV
        # export is rendered from them.
        return []
    lower = {c.lower(): (c, info) for c, info in src_cols.items()}
    out = []
    for col in sorted(set(entry.get("dropped", {}))
                      | set(unknown_columns(entry, src_cols))):
        found = lower.get(col.lower())
        if not found:
            continue
        # the SOURCE half of the plan is the dump's own spelling: it is
        # what `renames` will read and what `etl_archived_columns` indexes
        # src_info by, and a manifest that says `programNo` where the
        # dump says `programno` was a KeyError mid-P4 before this. The
        # TARGET keeps the manifest's spelling, stable across dumps.
        real, info = found
        out.append((real, archived_column(col), archived_column_type(info)))
    return out


#: MySQL's identifier limit, and what the prefixes leave of it. A
#: preserved TABLE also carries a rebuild suffix (`__old`/`__new`), so it
#: has five fewer characters to work with than a preserved column.
IDENTIFIER_LIMIT = 64
MAX_PRESERVED_TABLE = (IDENTIFIER_LIMIT - len(ARCHIVED_PREFIX)
                       - len(REBUILD_OLD))
MAX_PRESERVED_COLUMN = IDENTIFIER_LIMIT - len(ARCHIVED_PREFIX)


def oversized_preserved_names(src_info: Dict[str, Dict[str, dict]],
                              preserved_tables: Sequence[str],
                              column_plans: Dict[str, Sequence[str]]
                              ) -> List[str]:
    """Names whose `import_archived_` form would not fit an identifier.

    The manifest's own names are far inside the limit (the longest
    preserved table is 37 characters, the longest dropped column 25), but
    a clinic's fork names its own tables and columns, and those arrive
    unclassified. Failing on the ALTER halfway through the loop would
    leave a half-preserved import; this is checked before the first
    write, next to `unsafe_identifiers`, whose remedy it shares: rename
    in the source and re-export.

    Returns one problem string per offending name, empty when all fit."""
    out = []
    for table in sorted(preserved_tables):
        if len(table) > MAX_PRESERVED_TABLE:
            out.append(
                "{0}: preserving it as {1}{0} would exceed MySQL's "
                "{2}-character identifier limit (max {3} characters for a "
                "preserved table) — rename it in the source and re-export"
                .format(table, ARCHIVED_PREFIX, IDENTIFIER_LIMIT,
                        MAX_PRESERVED_TABLE))
    for table in sorted(column_plans):
        for col in sorted(column_plans[table]):
            if len(col) > MAX_PRESERVED_COLUMN:
                out.append(
                    "{0}.{1}: preserving it as {2}{1} would exceed MySQL's "
                    "{3}-character identifier limit (max {4} characters "
                    "for a preserved column) — rename it in the source and "
                    "re-export".format(table, col, ARCHIVED_PREFIX,
                                       IDENTIFIER_LIMIT,
                                       MAX_PRESERVED_COLUMN))
    return out


#: Endings this tool gives the archive-schema working tables it builds next
#: to a table (the shadow suffixes, then the rebuild ones). A staged table
#: whose own name ends in one could be the exact name of such a helper, say
#: a vendor `Consent__live`: preserving it would replace the helper, or the
#: helper would replace it, and the verification would read the wrong rows.
RESERVED_HELPER_SUFFIXES = tuple(
    s for s in SHADOW_SUFFIXES if s) + (REBUILD_NEW, REBUILD_OLD)


def reserved_helper_names(source_tables: Sequence[str]) -> List[str]:
    """Staged tables named like one of this tool's working tables.

    No OSCAR 19 table has a double underscore in its name, so only a
    fork's own table can be refused here. Checked before the first write,
    with the same remedy as `oversized_preserved_names`.

    Returns one problem string per offending table, empty when none."""
    out = []
    for table in sorted(source_tables):
        suffix = next((s for s in RESERVED_HELPER_SUFFIXES
                       if table.endswith(s)), None)
        if suffix:
            out.append(
                "{0}: import-o19 reserves names ending in {1} for the "
                "working tables it builds, so preserving this table could "
                "overwrite one — rename it in the source and re-export"
                .format(table, suffix))
    return out


#: MySQL's hard ceiling on the sum of a row's declared column widths.
#: BLOB/TEXT contribute only their pointer, which is why a table can
#: declare far more than this in text and still be legal. InnoDB's
#: separate ~8126-byte IN-ROW limit is softer (DYNAMIC row format, the
#: server default here, pushes long variable-length values off-page) and
#: several CARLOS tables already rely on that, so it is not the gate.
MAX_ROW_BYTES = 65535

#: bytes per character assumed when measuring a declared width. CARLOS
#: runs utf8mb4, which is also what the charset repair converts INTO, so
#: 4 is what MySQL itself will use for the columns this adds. A latin1
#: column is over-measured by this, which is the safe direction for a
#: check that refuses before writing.
CHARSET_MAX_LEN = 4

_INT_WIDTHS = (("tinyint", 1), ("smallint", 2), ("mediumint", 3),
               ("bigint", 8), ("int", 4), ("float", 4), ("double", 8),
               ("datetime", 8), ("timestamp", 4), ("date", 3),
               ("time", 3), ("year", 1), ("bit", 8))


def column_bytes(column_type: str) -> int:
    """The declared width one column contributes to the row limit.

    An estimate on purpose, and deliberately not a re-implementation of
    MySQL's own arithmetic: it decides a refusal, and the alternative to
    an estimate here is the ALTER failing half-way through the table
    loop with the import already part-written."""
    t = (column_type or "").lower().strip()
    m = re.match(r"(var)?char\s*\(\s*(\d+)", t)
    if m:
        # a VARCHAR also stores a 1-2 byte length prefix
        return int(m.group(2)) * CHARSET_MAX_LEN + (2 if m.group(1) else 0)
    for name, size in (("tinytext", 9), ("tinyblob", 9),
                       ("mediumtext", 11), ("mediumblob", 11),
                       ("longtext", 12), ("longblob", 12)):
        if name in t:
            return size
    if "text" in t or "blob" in t:
        return 10
    m = re.match(r"(?:decimal|numeric)\s*\(\s*(\d+)", t)
    if m:
        return int(m.group(1)) // 2 + 2
    for name, size in _INT_WIDTHS:
        if t.startswith(name):
            return size
    if t.startswith("enum") or t.startswith("set"):
        return 2
    # BINARY/VARBINARY declare a byte length like their character
    # cousins, and a fork's VARBINARY(60000) is precisely the column that
    # would slip past this gate if it fell through to the fixed default
    m = re.match(r"(var)?binary\s*\(\s*(\d+)", t)
    if m:
        return int(m.group(2)) + (2 if m.group(1) else 0)
    # a type this does not know, but which declares a length, is measured
    # by that length rather than guessed at: over-measuring only makes
    # the refusal more cautious, under-measuring lets the ALTER through
    m = re.search(r"\(\s*(\d+)", t)
    if m:
        return int(m.group(1))
    return 8            # unknown and unsized: a middling fixed width


def oversized_rows(table: str, dst_cols: Dict[str, dict],
                   plan: Sequence[Tuple[str, str, str]]) -> Optional[str]:
    """Why this table cannot take its `import_archived_` columns, or None.

    MySQL refuses an `ALTER TABLE ... ADD COLUMN` that would push the
    row's declared width past `MAX_ROW_BYTES`, and it refuses it at the
    ALTER -- which in the table loop means part-way through an import.
    Checked before the first write instead.

    Not a theoretical limit for a clinic that forked its schema: the
    manifest's own curated columns leave every CARLOS table under a
    quarter of the ceiling (the widest, formLabReq07, reaches 17 KB of
    65 KB), but the columns a fork added are unbounded and arrive
    unclassified."""
    # only the columns still to be ADDED: on a resume the target already
    # carries some of them, and counting those twice (once in dst_cols,
    # once in the plan) would refuse a table that in fact has room
    pending = [(s, t, c) for s, t, c in plan if t not in dst_cols]
    if not pending:
        return None
    current = sum(column_bytes(c.get("column_type"))
                  for c in dst_cols.values())
    added = sum(column_bytes(ctype) for _src, _target, ctype in pending)
    if current + added <= MAX_ROW_BYTES:
        return None
    plan = pending
    # NOT "their values are still captured": this is a pre-check, and
    # its lines go to the die() that ends P4 before any table is copied.
    # Nothing reaches o19_archive, and an operator told their data was
    # safely archived would have been told something that had not
    # happened and now never will on this run.
    #
    # It does not claim "nothing was written" either. That sentence
    # belongs to `precheck_scope`, which the die() header already
    # carries, and only it can tell the two cases apart: a fresh run is
    # untouched, but `normalize_table_case` has already RENAMEd staging
    # tables by here, and a --resume whose ledger records work stands on
    # the earlier phases' writes.
    return ("{0}: preserving {1} column(s) on it would take the row from "
            "roughly {2} to {3} bytes of declared width, past MySQL's "
            "{4}-byte row limit ({5}). The import refuses before adding "
            "the column, because it cannot be added and a table whose "
            "fork columns have no home is not a migration this tool will "
            "half-perform: narrow or remove these columns in the source "
            "and re-export, or migrate this table's fork columns by hand "
            "and re-run."
            .format(table, len(plan), current, current + added,
                    MAX_ROW_BYTES,
                    ", ".join(t for _s, t, _c in plan)))


#: server refusals that mean "this table cannot take another column",
#: as opposed to a statement that is wrong. 1117 is MySQL/MariaDB's
#: table-definition ceiling (measured on MariaDB 10.11: a 1227-column
#: MyISAM form took 169 more and refused the 170th); 1118 is the row-size
#: one, which `oversized_rows` predicts arithmetically but which a
#: charset or row format this tool did not model could still reach.
TWIN_CAPACITY_ERRNOS = ("1117", "1118")


def twin_capacity_error(exc) -> bool:
    """Whether a server error says the table has no room for the
    `import_archived_` columns (rather than that the SQL is wrong)."""
    text = str(getattr(exc, "stderr", "") or exc)
    return any("ERROR {0} ".format(n) in text for n in TWIN_CAPACITY_ERRNOS)


def archived_twin_probe_sql(table: str, dst_schema: str,
                            plan: Sequence[Tuple[str, str, str]],
                            dst_cols: Dict[str, dict]) -> Optional[str]:
    """Ask the SERVER whether this table can take its twins, changing
    nothing.

    A TEMPORARY table `LIKE` the target carries the real definition --
    every column, charset and row format -- and lives only for the
    connection that creates it, so a refusal leaves nothing behind and a
    success writes nothing to clean up. Both statements go in ONE call
    because each call is its own client invocation.

    Modelling the ceiling instead would mean reimplementing MySQL's
    table-definition arithmetic; the answer that matters is the one the
    server will give when P4 runs the real ALTER."""
    adds = archived_column_clauses(table, plan, dst_cols)
    if not adds:
        return None
    probe = "__o19_twin_probe"
    return ("CREATE TEMPORARY TABLE `{0}`.`{1}` LIKE `{0}`.`{2}`; "
            "ALTER TABLE `{0}`.`{1}` {3}".format(
                dst_schema, probe, table, ", ".join(adds)))


def archived_column(col: str) -> str:
    """The live-schema column under which a source column is preserved."""
    return ARCHIVED_PREFIX + col


def archived_column_type(info: dict) -> str:
    """The declared type an `import_archived_` column takes: the source
    column's own, with its character set and collation carried along
    when it has one.

    The charset is not decoration. Without it the ALTER's new column
    takes the TARGET table's default -- utf8mb4 on CARLOS -- while the
    staging column is latin1, and the two are not the same capacity:
    TEXT is 65535 BYTES, so a latin1 `text` holds 65535 characters and a
    utf8mb4 `text` as few as 16383. Measured on MariaDB 10.11, a full
    latin1 TEXT of accented characters copied verbatim into a utf8mb4
    `text` lands truncated to 32767 characters -- with a warning under
    the non-strict ETL mode, which is to say silently. Declared in the
    source's own charset, the archived column holds the same bytes at
    the same capacity, and the verbatim copy really is verbatim.

    `column_type` from information_schema never carries a charset, so
    this is the one place the clause is added; `column_bytes` matches
    its type regexes at the start of the string and is unaffected. A
    column with no charset (a number, a date, a BLOB) or one introspected
    without the charset columns is returned as its bare type."""
    coltype = info.get("column_type") or ""
    charset = info.get("charset")
    if not charset:
        return coltype
    out = "{0} CHARACTER SET {1}".format(coltype, charset)
    if info.get("collation"):
        out += " COLLATE {0}".format(info["collation"])
    return out


def add_archived_column_statements(table: str, dst_schema: str,
                                   plan: Sequence[Tuple[str, str, str]],
                                   dst_cols: Dict[str, dict]) -> List[str]:
    """The ALTERs that add one table's `import_archived_` columns.

    Always NULLable and never defaulted: `missing_required_columns`
    aborts the whole run on a NOT NULL target column the copy does not
    fill, and a row the dump has no value for must read as "no value",
    not as a fabricated one.

    MySQL 8 has no `ADD COLUMN IF NOT EXISTS`, so a column already there
    is skipped from the introspected schema -- which is also what makes a
    resumed run a no-op rather than a duplicate-column error. The COMMENT
    is for the operator reading `SHOW CREATE TABLE` a year from now: it
    names the OSCAR 19 column the values came from."""
    adds = archived_column_clauses(table, plan, dst_cols)
    if not adds:
        return []
    # ONE statement, not one per column: MySQL applies a multi-clause
    # ALTER atomically, so a table whose definition cannot hold them all
    # is left exactly as it was. Adding them one at a time took a live
    # BC formRourke2009 to 169 orphan `import_archived_` columns and no
    # data before the server refused the 170th.
    return ["ALTER TABLE `{0}`.`{1}` {2}".format(
        dst_schema, table, ", ".join(adds))]


def archived_column_clauses(table: str,
                            plan: Sequence[Tuple[str, str, str]],
                            dst_cols: Dict[str, dict]) -> List[str]:
    """The `ADD COLUMN` clauses for the twins not already present."""
    out = []
    for src_col, target, coltype in plan:
        if target in dst_cols:
            continue
        out.append(
            "ADD COLUMN `{0}` {1} NULL COMMENT "
            "'OSCAR 19 {2}.{3} preserved by import-o19'".format(
                target, coltype, table, src_col))
    return out


def with_archived_columns(entry: dict, plan: Sequence[Tuple[str, str, str]]
                          ) -> dict:
    """`entry` with its `import_archived_` columns folded into the copy.

    The mapping mechanism is the manifest's own: `renames` is
    target -> source, exactly the direction `source_expr` reads, so the
    prefixed column is filled by `s.<source>` with no new machinery.
    `archived_cols` records which targets they are, because those are the
    ones that must be copied VERBATIM -- `sanitize_expr` would rewrite a
    zero date to NULL, and an archived value that differs from the source
    is not an archive."""
    if not plan:
        return entry
    out = dict(entry)
    out["cols"] = list(entry.get("cols", [])) + [t for _s, t, _c in plan]
    renames = dict(entry.get("renames", {}))
    renames.update({t: s for s, t, _c in plan})
    out["renames"] = renames
    out["archived_cols"] = {t: s for s, t, _c in plan}
    return out


def unknown_column_shadow_statements(table: str, entry: dict,
                                     src_schema: str, archive_schema: str,
                                     src_cols: Dict[str, dict]) -> List[str]:
    """Shadow-capture vendor-fork columns (o19_archive.<table>__unknown_cols)
    for every row where any of them holds a value — the verification copy
    behind the `unknown-as-archive` sign-off.

    The live copy is `import_archived_<col>` on the table itself, which
    carries every row rather than only the ones with a value. Takes the
    manifest's view of the entry, for the reason `shadow_statements`
    gives."""
    extra = unknown_columns(entry, src_cols)
    if not extra:
        return []
    # case-insensitively, like effective_entry: a dump spelling the key
    # differently would otherwise drop the row identifier and leave the
    # captured values with nothing to join back to
    lower = {c.lower(): c for c in src_cols}
    context = [lower[entry.get("renames", {}).get(c, c).lower()]
               for c in _context_cols(entry)
               if entry.get("renames", {}).get(c, c).lower() in lower]
    select_cols = list(dict.fromkeys(context + extra))
    shadow = "{0}__unknown_cols".format(table)
    # the extra columns are the dump's own names: quoted, never trusted
    cols = ", ".join("s." + ident(c) for c in select_cols)
    predicate = " OR ".join("s.{0} IS NOT NULL".format(ident(c))
                            for c in extra)

    def build(scratch: str) -> List[str]:
        return ["CREATE TABLE `{0}`.{1} AS SELECT {2} FROM `{3}`.`{4}` s "
                "WHERE {5}".format(archive_schema, ident(scratch), cols,
                                   src_schema, table, predicate)]
    return rebuild_statements(archive_schema, shadow, build)


def chunk_windows(lo: int, hi: int, size: int = CHUNK_ROWS
                  ) -> List[Tuple[int, int]]:
    """(exclusive-low, inclusive-high] PK windows covering [lo, hi]."""
    if hi < lo:
        return []
    windows = []
    start = lo - 1
    while start < hi:
        end = min(start + size, hi)
        windows.append((start, end))
        start = end
    return windows


# --- seed reconciliation ---------------------------------------------------

ADMIN_COLUMN_CANDIDATES = ("provider_no", "providerNo", "user_name")


def seed_admin_statements(dst_schema: str, admin_user: str,
                          admin_provider_no: str, password_hash: str,
                          pin: str) -> List[str]:
    """Strictly-ordered start of the seed script: create the break-glass
    admin (mirroring the seeded clinician's roles) BEFORE any seed row is
    deleted."""
    seed_pn = _sql_str(o19map_schema.SEED_PROVIDER_NO)
    user = _sql_str(validate_admin_user(admin_user))
    pn = _sql_str(admin_provider_no)
    return [
        # provider row cloned from the seeded clinician, new id + name
        "INSERT INTO `{0}`.provider (provider_no, last_name, first_name, "
        "provider_type, specialty, status, lastUpdateUser, lastUpdateDate) "
        "SELECT '{1}', 'Admin', '{2}', provider_type, specialty, '1', "
        "'{1}', NOW() FROM `{0}`.provider WHERE provider_no = '{3}'"
        .format(dst_schema, pn, user, seed_pn),
        "INSERT INTO `{0}`.security (user_name, password, provider_no, "
        "pin, forcePasswordReset, lastUpdateUser, lastUpdateDate) VALUES "
        "('{1}', '{2}', '{3}', '{4}', 1, '{3}', NOW())"
        .format(dst_schema, user, _sql_str(password_hash), pn,
                _sql_str(pin)),
        # roles cloned ACTIVE: hasPrivilege counts only activeyn = 1 rows,
        # and the column's default is NULL (an inert admin, found in M8)
        "INSERT INTO `{0}`.secUserRole (provider_no, role_name, orgcd, "
        "activeyn, lastUpdateDate) SELECT '{1}', role_name, "
        "IFNULL(orgcd, 'R0000001'), 1, NOW() FROM "
        "`{0}`.secUserRole WHERE provider_no = '{2}'"
        .format(dst_schema, pn, seed_pn),
    ]


def admin_user_conflicts_sql(src_schema: str, admin_user: str) -> str:
    """COUNT of clinic logins that already use the break-glass name:
    security.user_name is UNIQUE, so a collision would abort the copy
    mid-run (and a retry would keep failing)."""
    return ("SELECT COUNT(*) FROM `{0}`.security WHERE user_name = '{1}'"
            .format(src_schema, _sql_str(validate_admin_user(admin_user))))


def seed_admin_cleanup_statements(dst_schema: str, admin_user: str,
                                  admin_provider_no: str) -> List[str]:
    """Remove a partially created break-glass admin (an interrupted first
    attempt) so the seed script can re-run from the top. Targets only the
    admin's own identity — the clinic's rows are not yet in the target
    when this runs, and provider_no is above the clinic's range anyway."""
    user = _sql_str(validate_admin_user(admin_user))
    pn = _sql_str(admin_provider_no)
    return [
        "DELETE FROM `{0}`.secUserRole WHERE provider_no = '{1}'"
        .format(dst_schema, pn),
        "DELETE FROM `{0}`.security WHERE user_name = '{1}' AND "
        "provider_no = '{2}'".format(dst_schema, user, pn),
        "DELETE FROM `{0}`.provider WHERE provider_no = '{1}'"
        .format(dst_schema, pn),
    ]


def seed_delete_statements(dst_schema: str) -> List[str]:
    """The deletes that remove the deploy's own seeded clinician
    (`carlosdoc`) and everything hanging off it, so the clinic's own
    provider rows land id-intact."""
    return ["DELETE FROM `{0}`.`{1}` WHERE {2}".format(dst_schema, t, where)
            for t, where in o19map_schema.CARLOSDOC_SEED_DELETES]


def seed_group_tables() -> List[str]:
    """The tables `seed_delete_statements` touches, deduplicated and
    sorted. The copy loop consults this to use the admin-preserving
    retry delete instead of the generic one."""
    return sorted({t for t, _ in o19map_schema.CARLOSDOC_SEED_DELETES})


def seed_group_retry_delete(table: str, dst_schema: str, admin_user: str,
                            admin_provider_no: str,
                            dst_cols: Dict[str, dict]) -> str:
    """Re-clear a seed-group table WITHOUT touching the break-glass admin
    (the generic delete-and-recopy retry would wipe it)."""
    if "user_name" in dst_cols:
        keep = "user_name <> '{0}'".format(_sql_str(admin_user))
    elif "provider_no" in dst_cols:
        keep = "provider_no <> '{0}'".format(_sql_str(admin_provider_no))
    elif "providerNo" in dst_cols:
        keep = "providerNo <> '{0}'".format(_sql_str(admin_provider_no))
    else:
        keep = "1=1"
    return "DELETE FROM `{0}`.`{1}` WHERE {2}".format(
        dst_schema, table, keep)


def force_reset_statement(dst_schema: str) -> str:
    """Sets `forcePasswordReset` on every carried login: OSCAR 19 password
    hashes come across, so each provider is made to choose a new one at
    first sign-in under CARLOS."""
    return ("UPDATE `{0}`.security SET forcePasswordReset = 1"
            .format(dst_schema))


# --------------------------------------------------------------------------
# pre-checks (loud, before any write)
# --------------------------------------------------------------------------

def missing_required_columns(entry: dict,
                             dst_cols: Dict[str, dict]) -> List[str]:
    """CARLOS-added NOT NULL columns without a default and without a
    value_exprs entry: the insert would fail — abort with curation
    guidance instead of failing mid-copy."""
    copied = set(entry["cols"])
    ve = set(entry.get("value_exprs", {}))
    out = []
    for col, info in dst_cols.items():
        if col in copied or col in ve:
            continue
        if (not info["nullable"] and not info["has_default"]
                and not info["auto_increment"]):
            out.append(col)
    return sorted(out)


def credential_rows(plain, src_schema: str,
                    src_info: Dict[str, Dict[str, dict]]
                    ) -> List[Tuple[str, int]]:
    """(table, rows) for every CREDENTIAL_TABLES table the dump carries
    with at least one row."""
    out = []
    for table in getattr(o19map_schema, "CREDENTIAL_TABLES", ()):
        if table not in src_info:
            continue
        n = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
            src_schema, table))[0][0])
        if n:
            out.append((table, n))
    return out


LOB_BYTE_CAPACITY = {**schema_contract.TEXT_BYTE_CAPACITY, **schema_contract.BLOB_BYTE_CAPACITY}
BYTE_CAPACITY_TYPES = tuple(LOB_BYTE_CAPACITY)


def src_col(src_cols: Dict[str, dict], name: str) -> Optional[dict]:
    """The staged column, matched the way effective_entry decides a
    column is present: case-insensitively. MySQL resolves column names
    case-insensitively, so a dump spelling a column differently still
    copies — and a case-sensitive lookup here would silently skip the
    guard for exactly that column."""
    got = src_cols.get(name)
    if got is not None:
        return got
    lower = name.lower()
    for have, info in src_cols.items():
        if have.lower() == lower:
            return info
    return None


def direct_bytes_fit(source: dict, target: dict) -> bool:
    """An upper bound for an unmodified column in the target encoding."""
    size = source.get("octet_len") or 0
    capacity = target.get("octet_len") or 0
    if size <= 0 or capacity <= 0:
        return False
    if target["type"].endswith("blob"):
        binary = source["type"] in ("binary", "varbinary") or source["type"] in schema_contract.BLOB_BYTE_CAPACITY
        return binary and size <= capacity
    charset = source.get("charset")
    if ((source["type"] not in ("char", "varchar") and source["type"] not in schema_contract.TEXT_BYTE_CAPACITY)
            or target.get("charset") != "utf8mb4"
            or charset == "binary" or charset not in schema_contract.CHARSET_MAX_BYTES):
        return False
    if charset in ("ascii", "utf8", "utf8mb3", "utf8mb4"):
        return size <= capacity
    # A TEXT declaration caps bytes. CHAR/VARCHAR also has a declared
    # character count. One input byte can contribute at most four UTF-8 bytes.
    chars = size
    if source["type"] in ("char", "varchar"):
        chars = min(size, source.get("char_len") or size)
    return chars * 4 <= capacity


def target_width(dest):
    if dest["type"] in BYTE_CAPACITY_TYPES:
        return dest.get("octet_len") or LOB_BYTE_CAPACITY[dest["type"]], "bytes"
    return dest["char_len"], "characters"


def overlength_precheck_sql(table: str, entry: dict, src_schema: str,
                            dst_cols: Dict[str, dict],
                            src_cols: Dict[str, dict],
                            repaired: Optional[set] = None,
                            archive_schema: Optional[str] = None,
                            deferred: Optional[set] = None,
                            *, direct_counts=None, proven=None,
                            ) -> List[Tuple[str, str]]:
    """(column, COUNT-sql) pairs for target text columns that cannot hold
    what the source has — a non-zero count must ERROR, never truncate.
    Counted on the REPAIRED text where a charset repair applies ('Ã©' is
    two characters, 'é' one): the text that will be stored is what must
    fit.

    TEXT and BLOB capacity is in BYTES, so a same-declared column is not
    the same capacity when the charset widens: a latin1 `text` holds
    65535 characters, a utf8mb4 `text` 65535 bytes. Those columns are
    measured in bytes unless their actual column definitions prove a
    direct copy fits. Sized types (VARCHAR/CHAR) use character counts."""
    out = []
    helper_columns = archive_slot_columns(entry)
    for c in entry["cols"]:
        d = dst_cols.get(c)
        source = entry.get("renames", {}).get(c, c)
        s = src_col(src_cols, source)
        if not d or (not s and c not in entry.get("value_exprs", {})):
            continue
        if c in helper_columns:
            continue          # no helper yet: this runs before the loop
        if c in entry.get("fk_remap", {}) and c not in entry.get("value_exprs", {}):
            if d["type"] not in BYTE_CAPACITY_TYPES and not d["char_len"]:
                continue
            # ID maps hold signed BIGINTs (at most 20 decimal characters).
            # On a required target an unmatched ID keeps its source value.
            raw_fits = (s and s["type"] in ("char", "varchar") and 0 < s["char_len"] <= d["char_len"]
                        and c not in (repaired or ()))
            if d["type"] in ("char", "varchar") and d["char_len"] >= 20 and (d["nullable"] or raw_fits):
                continue
            if not archive_schema:
                if deferred is not None:
                    deferred.add(table + "." + c)
                continue
        expr = source_expr(entry, c, repaired, archive_schema, d["nullable"])
        direct = expr == "s." + ident(source) and s is not None
        cap, unit = target_width(d)
        if unit == "bytes":
            if direct and direct_bytes_fit(s, d):
                if proven is not None:
                    proven.append(c)
                continue
            # a BLOB is bytes, not text: converting it through utf8mb4
            # would measure a re-encoding of binary data (and could
            # reject a perfectly valid scanned document). Only the TEXT
            # family is measured as the target will store it.
            if d["type"].endswith("blob"):
                measure = "OCTET_LENGTH({0})".format(expr)
            else:
                charset = d.get("charset", "utf8mb4")
                if not charset or not re.fullmatch("[a-zA-Z0-9_]+", charset):
                    raise QueryError("{0}.{1}: missing or invalid target text encoding".format(table, c))
                measure = "LENGTH(CONVERT({0} USING {1}))".format(expr, charset)
        else:
            chars = (s or {}).get("char_len") or 0
            needs_measurement = d["type"] in ("char", "varchar") and (not direct or not chars)
            if not cap or (not needs_measurement and chars <= cap):
                continue
            measure = "CHAR_LENGTH({0})".format(expr)
        sql = ("SELECT COUNT(*), COALESCE(MAX({2}), 0) FROM {0}.{1} s WHERE {2} > {3}"
               .format(ident(src_schema), ident(table), measure, cap))
        if direct and direct_counts is not None:
            # This COUNT uses only identifiers, a validated charset and numeric bounds.
            # A derived expression can contain clinical literals and cannot be traced as SQL.
            direct_counts.add(c)
        out.append((c, sql))
    return out


def chunk_bounds(query, schema, table, key):
    col = ident(key)
    (bounds,) = query("SELECT IFNULL(MIN({0}),0), IFNULL(MAX({0}),0) FROM {1}.{2}"
                      .format(col, ident(schema), ident(table)))
    lo, hi = map(int, bounds)
    if hi < lo:
        raise ValueError("invalid source key range")
    return lo, hi


def range_error(operation, exc):
    reason = _query_reason(exc)
    if "ERROR 1030" in reason and "innodb" in reason.lower():
        reason += ". Check the MariaDB error log at the time of this statement for the InnoDB diagnostic."
    return QueryError(operation + ": " + reason, getattr(exc, "stderr", ""),
                      client_exit_status=getattr(exc, "client_exit_status", None))


def check_windows(query, schema, table, entry, src_cols):
    """Partition a read only when the staged key covers every row and is indexed."""
    key = entry.get("chunk_by")
    column = src_col(src_cols, key) if key else None
    if not column or column["type"] not in INTEGER_TYPES or column.get("nullable") is not False:
        return (None,)
    try:
        indexes = query("SELECT COLUMN_NAME FROM information_schema.STATISTICS "
                        "WHERE TABLE_SCHEMA = '{0}' AND TABLE_NAME = '{1}' AND COLUMN_NAME = '{2}' "
                        "AND SEQ_IN_INDEX = 1 AND INDEX_TYPE = 'BTREE' LIMIT 1"
                        .format(sql_escape(schema), sql_escape(table), sql_escape(key)))
        if not indexes:
            return (None,)
        lo, hi = chunk_bounds(query, schema, table, key)
        if (hi - lo) // CHUNK_ROWS + 1 > MAX_CHUNK_WINDOWS:
            raise ValueError("source key range exceeds the import limit of {0} windows".format(MAX_CHUNK_WINDOWS))
        return chunk_windows(lo, hi)
    except Exception as exc:
        raise range_error("{0}.{1}: could not determine the range to check".format(table, key), exc) from exc


def window_filter(key, window):
    return (" AND s.{0} > {1} AND s.{0} <= {2}".format(ident(key), *window)
            if window else "")


def window_label(key, window):
    return " ({0} {1}..{2})".format(key, window[0] + 1, window[1]) if window else ""


def window_aggregates(query, sql, label, key, window, size):
    try:
        (row,) = query(sql + window_filter(key, window))
        values = tuple(map(int, row))
        if len(values) != size or any(v < 0 for v in values):
            raise ValueError("invalid aggregate result")
        return values
    except Exception as exc:
        raise range_error(label + window_label(key, window) + " could not be checked", exc) from exc


def _table_diagnostic(src, table, dst, target_table, entry, src_cols, dst_cols, columns, archive):
    # Use the copy's resolved expression for both curated values and FK lookups.
    # Only identifier tokens reach the trace. A charset repair adds no table reads.
    expressions = {col: source_expr(entry, col, None, archive, dst_cols[col].get("nullable"))
                   for col in columns if col in entry.get("value_exprs", {})
                   or (archive and col in entry.get("fk_remap", {}))}
    return o19debug.table_fields(src, table, dst, target_table, entry, src_cols, columns,
                                 expressions=expressions, archive=archive)


def _width_diagnostic(context, column, src_cols, dest):
    source = context["source_column_by_target"][column]
    fields = dict(context, source_column_by_target={column: source})
    for key in ("expression_source_columns", "archive_reads_by_target", "adaptive_columns"):
        all_columns = fields.pop(key, {})
        if column in all_columns:
            fields[key] = {column: all_columns[column]}
    # Defaults and enum members can contain values.
    for role, definition in (("source", src_cols.get(source, {})), ("target", dest)):
        fields[role + "_definition"] = {k: definition[k] for k in ("type", "charset", "char_len", "octet_len")
                                        if definition.get(k) is not None}
    limit, unit = target_width(dest)
    fields["limit_" + unit] = limit
    return fields


def width_problems(query, table, entry, schema, dst_cols, src_cols, repaired=None, archive_schema=None,
                   verified=None, deferred=None, *, diagnostics=None, phase="P4", target_schema=None,
                   target_table=None, completed=None):
    """Measure each unresolved width. Within one locked import, P4 can reuse a
    successful P2 count for identical SQL reading an unchanged staged column.
    Derived expressions are rechecked and no result survives a resume.
    P2 supplies a list so a later query error cannot discard completed
    column measurements. A partially scanned column is never added."""
    problems = [] if completed is None else completed
    direct_counts = set() if diagnostics else None
    proven = [] if diagnostics and diagnostics.verbose else None
    checks = overlength_precheck_sql(table, entry, schema, dst_cols, src_cols, repaired, archive_schema, deferred,
                                     direct_counts=direct_counts, proven=proven)
    if verified is not None:
        checks = [(col, sql) for col, sql in checks if sql not in verified]
    context = {}
    if diagnostics and (checks or proven):
        context = _table_diagnostic(schema, table, target_schema, target_table or table, entry, src_cols, dst_cols,
                                    [col for col, _ in checks] + (proven or []), archive_schema)
        for column in proven or ():
            diagnostics.record("width_proven", phase=phase, operation="verify width from column definitions",
                               **_width_diagnostic(context, column, src_cols, dst_cols[column]))
    if not checks:
        return problems
    key = entry.get("chunk_by")
    with o19debug.operation(diagnostics, phase, "find width check ranges", {"source_schema": schema,
                            "source_table": table}, key, scope="range discovery") as observed:
        windows = check_windows(query, schema, table, entry, src_cols)
        if observed is not None:
            observed["selected_scope"] = "whole table" if windows == (None,) else "ID ranges"
    for column, sql in checks:
        label = table + "." + column
        total, longest, first = 0, 0, ""
        width = _width_diagnostic(context, column, src_cols, dst_cols[column]) if diagnostics else {}
        for window in windows:
            if direct_counts and column in direct_counts:
                width["width_count_sql"] = sql + window_filter(key, window)
            with o19debug.operation(diagnostics, phase, "measure column width", width, key, window,
                                    scope="whole table") as observed:
                count, maximum = window_aggregates(query, sql, label, key, window, 2)
                if observed is not None:
                    observed["over_limit_rows"] = count
            if count and not total and window:
                first = ". First affected range" + window_label(key, window)
            total += count
            longest = max(longest, maximum)
        if total:
            limit, unit = target_width(dst_cols[column])
            adaptive = (entry.get(o19debug.ADAPTIVE_ENTRY_KEY) or {}).get(column)
            # adaptive_type_refusal admits only a declaration whose every
            # value fits the manifest's record of CARLOS's column, so this
            # is a target whose column is not the one the manifest records
            # (a --dev-target database the packaged schema gate never
            # checks) or a server whose metadata misdescribes it. Say which
            # rule put the column in the copy and, when the target's own
            # declaration differs, that it does: the rule decides from the
            # manifest so a rehearsal plans what a packaged import plans.
            origin = ""
            if adaptive:
                live = (dst_cols[column].get("column_type") or "").strip()
                drift = ""
                if live and _type_parts(live) != _type_parts(adaptive["carlos_type"]):
                    drift = (f"; this target declares it {_shown_type(live)}, not the manifest's "
                             f"{_shown_type(adaptive['carlos_type'])}, which the rule decided from")
                origin = (f" (not in the OSCAR 19 map: filled from the dump's {printable(adaptive['source_column'])}, "
                          f"declared {_shown_type(adaptive['source_type'])}, by the adaptive rule{drift})")
            problems.append(f"{label}{origin}: {total} value(s) exceed the target limit of {limit} {unit} "
                            f"(longest {longest} {unit}) — refusing to truncate{first}")
        elif (verified is not None and column not in (repaired or ())
              and column not in entry.get("value_exprs", {}) and column not in entry.get("fk_remap", {})):
            verified.add(sql)
    return problems


# --------------------------------------------------------------------------
# execution driver
# --------------------------------------------------------------------------

def progress_path(state_dir: str) -> str:
    """Path of the ETL checkpoint ledger inside a run's workspace."""
    return os.path.join(state_dir, "etl-progress.json")


def load_progress(state_dir: str, dump_sha256: Optional[str] = None,
                  schema_map_version: Optional[str] = None,
                  etl_contract: Optional[int] = None) -> Dict:
    """The ETL checkpoint ledger, BOUND to the staged dump's digest and to
    the manifest that classified it. Readers that only inspect the ledger
    pass neither; the ETL passes both and refuses to continue a ledger
    that belongs to a different dump or manifest (a mid-import target
    cannot be "started over" — the remedy is the pre-import snapshot). A
    ledger with table marks but no digest is untrusted and reset."""
    from .util import die
    try:
        with open(progress_path(state_dir), encoding="utf-8") as fh:
            progress = json.load(fh)
    except FileNotFoundError:
        progress = {"tables": {}}
    except (OSError, ValueError) as exc:
        die("cannot read the ETL ledger {0} ({1}) — the target may hold a "
            "partial copy: restore the pre-import snapshot and start over"
            .format(progress_path(state_dir), exc))
    progress.setdefault("tables", {})
    if dump_sha256:
        recorded = progress.get("dump_sha256")
        if recorded and recorded != dump_sha256:
            die("the ETL ledger in {0} belongs to a different dump "
                "(sha256 {1}...) than the one staged now ({2}...). The "
                "target may already hold rows from the first dump: "
                "restore the pre-import snapshot and start over."
                .format(state_dir, recorded[:12], dump_sha256[:12]))
        if not recorded and (progress["tables"]
                             or progress.get("admin_provider_no")):
            # the ledger carries writes it cannot attribute to a dump: a
            # reset would re-enter the seed block over a target that
            # already holds the admin — same remedy as a foreign dump
            die("the ETL ledger in {0} records writes but no dump digest; "
                "it cannot be trusted to resume. The target may already "
                "hold rows: restore the pre-import snapshot and start "
                "over.".format(state_dir))
        progress["dump_sha256"] = dump_sha256
    if schema_map_version:
        recorded = progress.get("schema_map_version")
        if not recorded and (progress["tables"]
                             or progress.get("admin_provider_no")):
            die("the ETL ledger in {0} carries table marks but no manifest "
                "version — its classification cannot be trusted. Restore "
                "the pre-import snapshot and start over.".format(state_dir))
        if recorded and recorded != schema_map_version and (
                progress["tables"] or progress.get("admin_provider_no")):
            die("the ETL ledger was written under manifest {0}; this "
                "package carries {1}. Tables marked done were classified "
                "differently — restore the pre-import snapshot and start "
                "over with one package version.".format(
                    recorded, schema_map_version))
        progress["schema_map_version"] = schema_map_version
    if etl_contract is not None:
        if (progress.get("tables") or progress.get("admin_provider_no")) and progress.get("etl_contract") != etl_contract:
            die("the ETL implementation contract changed during this partial import; finish with the original package or restore the pre-import snapshot")
        progress["etl_contract"] = etl_contract
    rules = progress.get("charset_rules")
    source_names = o19map_schema.TABLES.get("drugs", {}).get("renames", {})
    scoped = any(source_names.get(c, c) == "special"
                 for c in progress.get("repairs", {}).get("drugs", ()))
    if rules or (scoped and progress.get("etl_contract") == ETL_CONTRACT_VERSION):
        if (not isinstance(rules, dict)
                or rules.get("version") != o19_preflight.EXACT_CHARSET_VERSION
                or not isinstance(rules.get("columns"), dict)
                or set(rules["columns"]) != {"drugs.special"}):
            die("unknown or missing charset rule metadata; finish with the original package or restore the pre-import snapshot")
        measured = rules["columns"]["drugs.special"]
        names = {r[0] for r in o19_preflight.EXACT_CHARSET_RULES}
        if (not isinstance(measured, dict)
                or set(measured) != {"rows", "bad", "rules"}
                or type(measured.get("rows")) is not int or measured["rows"] <= 0
                or type(measured.get("bad")) is not int or measured["bad"] < 0
                or not isinstance(measured.get("rules"), dict)
                or set(measured["rules"]) != names
                or any(type(n) is not int or not 0 <= n <= measured["rows"]
                       for n in measured["rules"].values())):
            die("inconsistent charset rule counts in the ETL ledger; finish with the original package or restore the pre-import snapshot")
    return progress


def save_progress(state_dir: str, progress: Dict) -> None:
    # 0600 like the private text files (the roles ledger plans carry
    # provider numbers), and fsynced: a rename that lands before the data
    # would leave a ledger of zeroes describing writes that did happen
    """Persist the ETL ledger at 0600, durably.

    0600 because the roles plans it carries name provider numbers, and
    fsynced through `durable_json` because a rename landing before the
    data would leave a ledger of zeroes describing writes that did
    happen -- which a resume would then redo."""
    from . import o19import
    o19import.durable_json(progress_path(state_dir), progress)


# The numeric code decides whenever the client gave one: a bare "1054"
# substring test also matched a table name, a row id or a byte offset
# carrying those digits, and a bare "doesn't exist" also matches
# MariaDB's 1932 "doesn't exist in engine", which means a CORRUPT table.
# Either way a real failure would be classified as "absent at this patch
# level" — in the P7 spot check that silently skips a verification join,
# and in detect_repairs it would pass a failed charset scan as clean.
ABSENT_OBJECT_CODES = ("1054", "1146")
ERROR_CODE_RE = re.compile(r"ERROR\s+(\d+)")
ABSENT_OBJECT_TEXT_RE = re.compile(
    r"Unknown column|doesn't exist(?!\s+in\s+engine)", re.I)


class QueryError(RuntimeError):
    """A failed client statement: the message carries the SQL prefix for
    the operator, `stderr` the server's own error text — which is the only
    part the absent-object test may look at (the SQL can contain a patient
    id such as 1054)."""

    def __init__(self, message: str, stderr: str = "", *, client_exit_status=None):
        """`stderr` is kept separately because the verdict on an error
        must come from the SERVER's text: the statement in `message`
        can carry a patient identifier."""
        RuntimeError.__init__(self, message)
        self.stderr = stderr
        self.client_exit_status = client_exit_status


def absent_object_error(exc: Exception) -> bool:
    """True for the server's 'no such table/column' errors — judged on
    the client's stderr alone, not on the formatted message with the
    statement text in it."""
    text = getattr(exc, "stderr", None)
    if text is None:
        text = str(exc)
    text = text or ""
    code = ERROR_CODE_RE.search(text)
    if code:
        return code.group(1) in ABSENT_OBJECT_CODES
    return bool(ABSENT_OBJECT_TEXT_RE.search(text))


def repair_targets(table, column, entry):
    if (table, column) != o19_preflight.EXACT_CHARSET_SCOPE:
        return {column}
    return {c for c in entry.get("cols", (column,))
            if entry.get("renames", {}).get(c, c) == column
            and c not in entry.get("value_exprs", {}) and c not in entry.get("archived_cols", {})}


def detect_repairs(query, src_schema: str, accepted,
                   notes: Optional[List[str]] = None,
                   audit: Optional[dict] = None,
                   retained: Optional[Dict[str, int]] = None,
                   protect_charset_residuals: bool = True) -> Dict[str, set]:
    """Scan for repairable and unrepairable values and check each sign-off.
    The result maps tables to columns with repairable values. The repair
    itself is applied per ROW (repair_expr), never to a whole column. A
    scan query that fails for any reason other than the column being
    absent from this dump raises (never "clean")."""
    from .util import die
    repairs: Dict[str, set] = {}
    unrepairable: Dict[str, int] = {}
    for table, entry in o19map_schema.TABLES.items():
        for col in entry.get("charset_scan", ()):
            expr = "`{0}`".format(col)
            if (table, col) == o19_preflight.EXACT_CHARSET_SCOPE:
                try:
                    measured = o19_preflight.exact_charset_counts(
                        query, "`{0}`.`{1}`".format(src_schema, table), expr,
                        protect_charset_residuals)
                except Exception as exc:
                    if absent_object_error(exc):
                        if notes is not None:
                            notes.append("charset scan skipped: {0}.{1} not in this dump".format(table, col))
                        continue
                    raise RuntimeError("charset scan of {0}.{1} failed: {2}".format(table, col, exc)) from exc
                if measured["bad"]:
                    unrepairable["{0}.{1}".format(table, col)] = measured["bad"]
                if measured["rows"]:
                    targets = repair_targets(table, col, entry)
                    if not targets:
                        raise RuntimeError("charset repair has no writable target for drugs.special")
                    repairs.setdefault(table, set()).update(targets)
                    if audit is not None:
                        audit["version"] = o19_preflight.EXACT_CHARSET_VERSION
                        audit["columns"] = {"drugs.special": measured}
                    if notes is not None:
                        notes.append("drugs.special: {0} charset repair row(s); exact rules {1}: {2}".format(measured["rows"], o19_preflight.EXACT_CHARSET_VERSION, measured["rules"]))
                continue
            try:
                n = int(query(
                    "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE {2}".format(
                        src_schema, table,
                        double_encoded_predicate(expr)))[0][0])
            except Exception as exc:
                # a lower patch level may lack the column/table (already
                # reported as patch-level variance); anything else is a
                # failed scan and must not pass as "clean"
                if absent_object_error(exc):
                    if notes is not None:
                        notes.append("charset scan skipped: {0}.{1} not in "
                                     "this dump".format(table, col))
                    continue
                raise RuntimeError(
                    "charset scan of {0}.{1} failed: {2}"
                    .format(table, col, exc)) from exc
            pattern = (o19_preflight.TEXT_ENCODING_MARKER_RE if protect_charset_residuals
                       else MOJIBAKE_MARKER_RE)
            bad = int(query(
                "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE {2} IS NOT NULL AND "
                "{2} REGEXP {3} AND NOT ({4})".format(
                    src_schema, table, expr, pattern,
                    double_encoded_predicate(expr)))[0][0])
            # Thrice-encoded text SATISFIES the predicate — it round-trips
            # — so it is not in `bad`, and one repair hop leaves it still
            # mojibake while the report says the repair handled it. The
            # repair must be a fixed point: a value that still looks
            # double-encoded after repairing is not repairable here.
            multi = int(query(
                "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE ({2}) AND ({3})"
                .format(src_schema, table,
                        double_encoded_predicate(expr),
                        double_encoded_predicate(
                            REPAIR_TEMPLATE.format(expr))))[0][0])
            partial = (int(query("SELECT COUNT(*) FROM `{0}`.`{1}` WHERE {2}".format(
                src_schema, table, o19_preflight.partial_charset_repair(expr)))[0][0])
                       if protect_charset_residuals and n > multi else 0)
            if bad or multi or partial:
                unrepairable["{0}.{1}".format(table, col)] = bad + multi + partial
            if n > multi + partial:
                repairs.setdefault(table, set()).add(col)
                if notes is not None:
                    notes.append("{0}.{1}: {2} repairable row(s) "
                                 "detected".format(table, col, n - multi - partial))
    if unrepairable:
        flag = o19_preflight.KEEP_UNREPAIRABLE_TEXT
        lines = ["{0}: {1} value(s) with unresolved source encoding".format(
            column, count) for column, count in sorted(unrepairable.items())]
        if flag not in accepted:
            die("B8: the lossless charset repair could not verify these values:\n  "
                + "\n  ".join(lines)
                + "\nRe-run with --resume --accept {0} to carry the original text.".format(flag))
        if retained is not None:
            retained.update(unrepairable)
        if notes is not None:
            notes.extend(line + " kept as stored in OSCAR 19" for line in lines)
    if repairs and "charset-repair" not in accepted:
        cols = sorted("{0}.{1}".format(t, c)
                      for t, cs in repairs.items() for c in cs)
        die("double-encoded text detected in: {0}\nRe-run with "
            "--accept charset-repair to apply the per-row latin1->utf8mb4 "
            "repair during the copy.".format(", ".join(cols)))
    return repairs


def effective_entry(table: str, entry: dict,
                    src_cols: Dict[str, dict],
                    src_tables: Optional[set] = None,
                    protect_charset_residuals: bool = True,
                    ) -> Tuple[dict, List[str]]:
    """Intersect the manifest's column map with what the staged dump
    actually has (case-insensitive): a clinic at a lower patch level may
    lack columns the manifest superset knows. Missing sources are skipped
    WITH a report line — the target column then takes its default. An
    fk_remap whose PARENT table is absent from the dump is dropped with a
    note (no id map can exist for it) rather than left to fail."""
    # Early O19 issued access tokens with lifetime -1 before ServiceClient
    # acquired its configurable lifetime column. Restore THAT behavior only for
    # an absent column; a present NULL/zero/positive value must not be rewritten.
    entry = o19chart.fit(table, entry, src_cols)
    legacy_lifetime = (table == "ServiceClient" and "lifetime" in entry.get("cols", [])
                       and "lifetime" not in {c.lower() for c in src_cols})
    if legacy_lifetime:
        entry = dict(entry)
        entry["value_exprs"] = dict(entry.get("value_exprs", {}), lifetime="-1")
    legacy_undecided = (table == CONSENT_TABLE
                        and not any(c.lower() == "optout" for c in src_cols))
    if legacy_undecided:
        entry = dict(entry)
        entry["value_exprs"] = dict(entry.get("value_exprs", {}), optout="1")
    exact = [c for c in entry.get("cols", ())
             if (table, entry.get("renames", {}).get(c, c)) ==
             o19_preflight.EXACT_CHARSET_SCOPE
             and c not in entry.get("value_exprs", {})
             and c not in entry.get("archived_cols", {})]
    if exact:
        entry = dict(entry, _exact_charset_columns=exact)
    if not protect_charset_residuals and entry.get("charset_scan"):
        entry = dict(entry, **{PROTECT_CHARSET_RESIDUALS: False})
    have = {c.lower() for c in src_cols}
    renames = entry.get("renames", {})
    ve = entry.get("value_exprs", {})
    kept, skipped = [], []
    for c in entry.get("cols", []):
        if c in ve or renames.get(c, c).lower() in have:
            kept.append(c)
        else:
            skipped.append(c)
    notes = ["{0}.{1} absent from this dump — target default used"
             .format(table, c) for c in skipped]
    if legacy_lifetime:
        notes.append("ServiceClient.lifetime absent from this O19 schema — "
                     "preserving early O19 non-expiring issuance (-1)")
    if legacy_undecided:
        notes.append("Consent.optout absent from this dump — no decision "
                     "invented; records are preserved retired with optout=1")
    # a remap only makes sense for a column the copy actually reads from
    # the dump (a skipped or synthesized column has no source id to map)
    remap = {}
    for col, parent in entry.get("fk_remap", {}).items():
        if col in kept and col not in ve:
            remap[col] = parent
        else:
            notes.append("{0}.{1}: column absent from this dump — id "
                         "remap disabled".format(table, col))
    if src_tables is not None:
        for col, parent in sorted(remap.items()):
            if parent not in src_tables:
                notes.append("{0}.{1}: parent table {2} absent from this "
                             "dump — id remap disabled, raw ids kept"
                             .format(table, col, parent))
                del remap[col]
    # a column the OSCAR 19 map does not know, carried by a clinic on
    # another line, that CARLOS has under the same name: copied into it
    # (adaptive_decisions) rather than archived beside it. Named in the
    # CARLOS spelling, which is also how the copy reads it from the dump:
    # MySQL resolves a column name case-insensitively. Reported apart
    # from these notes (adaptive_report_lines), which are about what the
    # dump lacks rather than what it brings.
    taken = {c.lower() for c in kept}
    adapted = [d for d in adaptive_decisions(entry, src_cols)
               if d["refusal"] is None and d["column"].lower() not in taken]
    if not skipped and not adapted and remap == entry.get("fk_remap", {}):
        return entry, notes
    adjusted = dict(entry)
    adjusted["cols"] = kept + [d["column"] for d in adapted]
    if adapted:
        # which of the copy's columns only the adaptive rule put there:
        # every database operation on the table names them in the import
        # trace (o19debug.table_fields), and a width refusal says so
        adjusted[o19debug.ADAPTIVE_ENTRY_KEY] = dict(
            (d["column"], dict((k, d[k]) for k in (
                "source_column", "source_type", "source_charset",
                "source_nullable", "carlos_type", "carlos_nullable",
                "carlos_primitive", "origin")))
            for d in adapted)
    if remap:
        adjusted["fk_remap"] = remap
    else:
        adjusted.pop("fk_remap", None)
    return adjusted, notes


def missing_merge_keys(entry: dict, src_cols: Dict[str, dict]) -> List[str]:
    """Merge keys the staged dump does not carry, case-insensitively.

    `effective_entry` reduces `cols` and `fk_remap` to what the dump has,
    but it deliberately does NOT reduce `merge_keys`: a merge is an
    anti-join on the natural key, and a partial key is not a smaller
    correct key -- it silently folds distinct clinic rows onto one target
    row, or appends duplicates. So a dump missing a merge key is refused
    up front rather than merged on what is left.
    """
    have = {c.lower() for c in src_cols}
    renames = entry.get("renames", {})
    return [k for k in entry.get("merge_keys", ())
            if renames.get(k, k).lower() not in have]


def normalize_table_case(plain, src_schema: str,
                         src_tables: List[str],
                         state_dir: Optional[str] = None) -> List[str]:
    """Rename staged tables whose name differs from the manifest only by
    case (a source server with lower_case_table_names=1 dumps everything
    lower-cased) to the manifest spelling, so every later lookup matches.
    Returns report lines.

    Each rename is written to the ETL ledger BEFORE it runs, and the
    lines returned are the ledger's plus this run's. A rename is the one
    thing here that is not re-derivable: once `foo` is `Foo`, nothing in
    the schema says it was ever spelled otherwise, so a crash between
    the RENAME and the report line used to lose the record of a staged
    table having been renamed under the operator. Recorded first rather
    than after, so the worst case is a line the resume then makes true.

    `state_dir` is optional only for the pure tests: without it the
    lines are this run's alone, which is what the old behaviour was."""
    by_lower = {t.lower(): t for t in o19map_schema.TABLES}
    present = set(src_tables)
    progress = load_progress(state_dir) if state_dir else {}
    recorded = list(progress.get("renamed_tables") or [])
    lines = list(recorded)
    for live in sorted(src_tables):
        want = by_lower.get(live.lower())
        if want and want != live:
            if want in present:
                # both spellings exist (an old CAISI twin next to the
                # current table): the preflight blocks case twins; here
                # it is left alone rather than failing with error 1050.
                # Re-derivable every run -- both names are still there --
                # so it is reported, not persisted.
                lines.append("{0} left as is: {1} also exists".format(
                    live, want))
                continue
            line = "{0} -> {1}".format(live, want)
            if state_dir and line not in recorded:
                recorded.append(line)
                progress["renamed_tables"] = recorded
                save_progress(state_dir, progress)
                lines.append(line)
            elif not state_dir:
                lines.append(line)
            plain("RENAME TABLE `{0}`.{1} TO `{0}`.{2}".format(
                src_schema, ident(live), ident(want)))
    return lines


def precheck_scope(state_dir: str) -> str:
    """How a pre-check refusal must describe what already stands. Before
    the copy has written anything the whole import is untouched; on a
    resume whose ledger records work, the earlier phases' writes remain
    and only the copy stopped, so "nothing was written" would be a lie.
    Reads the ledger without binding it to a dump or manifest, and
    never fails: it only chooses a phrase for another refusal, so an
    unreadable ledger must not replace that refusal with its own.
    A ledger that parses but is not the mapping the writer produces is
    treated as unreadable rather than as an empty one — claiming
    "nothing was written" off a shape we do not recognise is the one
    wrong answer."""
    unreadable = ("the ETL ledger could not be read, so assume earlier "
                  "writes stand")
    try:
        with open(progress_path(state_dir), encoding="utf-8") as fh:
            progress = json.load(fh)
    except FileNotFoundError:
        return "nothing was written"
    except (OSError, ValueError):
        return unreadable
    if not isinstance(progress, dict):
        return unreadable
    tables = progress.get("tables")
    # load_progress setdefaults "tables" to {} on every path, so a ledger
    # without one as a mapping is not a shape this writer produces —
    # and "nothing was written" is the one wrong answer for a shape we
    # do not recognise
    if not isinstance(tables, dict):
        return unreadable
    if progress.get("admin_provider_no") or tables:
        return "no further writes were made"
    return "nothing was written"


def unknown_manifest_classes(tables: Dict[str, dict]) -> List[str]:
    """Refusal lines for manifest entries whose class the ETL cannot run.

    The dispatch in `run_etl` handles reference, drop, archive and merge
    by name and ends in `else: copy`, so a class nobody wrote a branch
    for is COPIED into the live schema. Neither half of P7 would notice:
    `preserved_content_parity` looks only at PRESERVED_CLASSES + merge,
    and `row_parity` skips what it does not recognise -- so the rows
    would land unverified, in the one place a wrong class is most
    expensive. Refused here, before the first write, naming the table and
    the class rather than the generator that emitted it (the operator
    reads this, and their remedy is a matching package version)."""
    bad = sorted("{0}: manifest class {1!r} is not one this build can "
                 "run ({2})".format(t, e.get("class"),
                                    ", ".join(KNOWN_CLASSES))
                 for t, e in tables.items()
                 if e.get("class") not in KNOWN_CLASSES)
    if not bad:
        return []
    return bad[:10] + (["... and {0} more".format(len(bad) - 10)]
                       if len(bad) > 10 else [])


ACCESS_CHANGES_ACCEPT = "access-changes"


def clinical_default_findings(ctx, plain, schema, src_info):
    """Inspect source decisions before P4 mutates the destination."""
    from . import o19props

    mandatory = []
    changes = []
    source = dict(o19props.load_clinic_properties(ctx["properties"])) if ctx.get("properties") else {}
    table_names = {name.lower(): name for name in src_info}
    enabled = {"true", "on", "yes"}
    disabled = {"false", "off", "no"}
    facility_filter = source.get("FILTER_ON_FACILITY", "").strip().lower()
    if facility_filter in enabled or (facility_filter and facility_filter not in disabled):
        changes.append("source facility filter is enabled or its value is unrecognized")
    programs = source.get("program", "").strip().lower()
    if programs not in disabled:
        for table in ("program_access", "program_client_restriction", "program_provider"):
            if table not in table_names:
                continue
            # The seed clinician belongs to the destination. A clinic can
            # reuse that provider number for a real login and membership.
            count = int(plain("SELECT COUNT(*) FROM `{0}`.{1}"
                              .format(schema, ident(table_names[table])))[0][0])
            if count:
                changes.append("{0} contains {1} potentially effective program rows".format(table, count))

    if "consenttype" in table_names:
        count = int(plain("SELECT COUNT(*) FROM `{0}`.{1} "
                          "WHERE LOWER(TRIM(type)) = 'provider_consent_filter'"
                          .format(schema, ident(table_names["consenttype"])))[0][0])
        if count:
            changes.append("source has a provider-specific consent type that CARLOS retires")

    # Do not infer a clinical login's facility when there is a choice,
    # including when a vendor dump omitted the link table altogether.
    if "facility" in table_names:
        facility = ident(table_names["facility"])
        active = int(plain(f"SELECT COUNT(*) FROM `{schema}`.{facility} WHERE disabled = 0")[0][0])
        if active > 1 and "provider_facility" not in table_names:
            mandatory.append("the source has multiple enabled facilities but no provider_facility table")
        elif {"provider", "provider_facility"} <= table_names.keys():
            provider = ident(table_names["provider"])
            links = ident(table_names["provider_facility"])
            invalid = int(plain(
                f"SELECT COUNT(*) FROM `{schema}`.{links} l JOIN `{schema}`.{provider} p "
                "ON p.provider_no = l.provider_no "
                f"LEFT JOIN `{schema}`.{facility} f ON f.id = l.facility_id AND f.disabled = 0 "
                "WHERE p.status = '1' AND f.id IS NULL")[0][0])
            missing = 0
            if active > 1 and "security" in table_names:
                security = ident(table_names["security"])
                missing = int(plain(
                    f"SELECT COUNT(*) FROM `{schema}`.{provider} p WHERE p.status = '1' "
                    f"AND EXISTS (SELECT 1 FROM `{schema}`.{security} s "
                    "WHERE s.provider_no = p.provider_no) AND NOT EXISTS "
                    f"(SELECT 1 FROM `{schema}`.{links} l WHERE l.provider_no = p.provider_no)")[0][0])
            if missing or invalid:
                mandatory.append("facility links need review before import "
                                 "({0} unassigned logins at a multi-facility clinic, "
                                 "{1} invalid or disabled links)".format(missing, invalid))

    # A development database has no packaged host. Still check the source
    # above and any deployment file explicitly supplied by the caller.
    if ctx.get("dev_target") and "deploy_properties" not in ctx:
        return mandatory, changes
    deploy_path = ctx.get("deploy_properties", o19props.PROPERTIES)
    try:
        deployed = dict(o19props.load_clinic_properties(deploy_path))
        for key in ("program", "FILTER_ON_FACILITY"):
            if deployed.get(key, "off").strip().lower() not in disabled:
                mandatory.append("set {0} to off in {1} before import"
                                 .format(key, deploy_path))
    except (OSError, ValueError):
        mandatory.append("could not verify deployed clinical access settings in " + deploy_path)

    return mandatory, changes


def login_problems(ctx, plain, src: str, src_info: Dict[str, Dict[str, dict]]) -> List[str]:
    """What the dump lacks so that nobody could log in, and live credentials without a sign-off.
    The preflight has a finding for each of these."""
    from . import o19roles  # imports this module; resolved lazily
    problems = []
    # tables the roles post-step reads from staging: a dump without them
    # is not an OSCAR 19 clinic dump, and the copy loop would skip the
    # absent ones, leaving CARLOS's seeded rows standing in for the
    # clinic's (Facility/clinic are the ones that also gate login)
    for table in ROLES_STEP_TABLES:
        if table not in src_info and table not in ("Facility", "clinic"):
            problems.append("the dump has no {0} table — not an OSCAR 19 "
                            "clinic dump".format(table))
    if "Facility" not in src_info:
        problems.append("the dump has no Facility table — not an OSCAR 19 "
                        "clinic dump")
    elif "disabled" not in src_info["Facility"]:
        problems.append("the dump's Facility table has no `disabled` "
                        "column — a patch level older than the import "
                        "supports")
    elif not int(plain(o19roles.enabled_facility_count_sql(src))[0][0]):
        problems.append("the dump has no enabled Facility row — CARLOS "
                        "cannot log anyone in without one; enable a "
                        "Facility in the source and re-export")
    if "clinic" not in src_info:
        problems.append("the dump has no clinic table — not an OSCAR 19 "
                        "clinic dump")
    elif not int(plain(o19roles.clinic_count_sql(src))[0][0]):
        problems.append("the dump has no `clinic` row — letterheads, "
                        "requisitions and consultations dereference it")
    # OAuth consumer secrets, signing keys: copied verbatim, they keep
    # working after cutover — carrying them is a recorded sign-off
    carried = credential_rows(plain, src, src_info)
    if carried and "carry-credentials" not in ctx["accepted"]:
        problems.append("the dump carries live credentials ({0}) — they "
                        "would keep working against the migrated system; "
                        "acknowledge with --accept carry-credentials and "
                        "rotate/verify them before go-live".format(
                            ", ".join("{0}: {1} row(s)".format(t, n)
                                      for t, n in carried)))
    return problems


def counted(query, checks):
    """(column, count) for every (column, COUNT statement). Up to 50 go into one statement: the
    client program is started for each statement, and a province has thousands of columns."""
    for first in range(0, len(checks), 50):
        part = checks[first:first + 50]
        row = query("SELECT " + ", ".join("({0})".format(sql) for _, sql in part))[0]
        for (column, _), count in zip(part, row, strict=True):
            yield column, int(count)


def etl_precheck_problems(ctx, plain, query, src_schema: str,
                          arch_schema: str,
                          src_info: Dict[str, Dict[str, dict]],
                          dst_info: Dict[str, Dict[str, dict]],
                          effective: Dict[str, dict],
                          repairs: Dict[str, set],
                          admin_user: Optional[str],
                          preflighted: bool = False) -> List[str]:
    """Every reason to refuse P4, gathered BEFORE the first write.

    `preflighted` is a dry run: the preflight has just measured the widths and
    looked at the tables and rows that a login needs, so they are left out here
    and not reported twice. A dry run may also have no admin_user yet.

    Returns the refusal lines; an empty list means the copy may start.
    Collecting rather than dying on the first problem is deliberate: an
    operator who has to re-export a dump wants the whole list, not one
    round trip per defect. The caller owns the die() so the phase's
    control flow stays in one place.

    Read-only by contract -- it counts and introspects, never writes,
    because the pristine-target guarantee P0 established still holds
    while it runs. The one apparent exception, `twin_capacity_problems`,
    keeps it: its probe is a TEMPORARY table, which lives and dies with
    the client invocation that creates it and is invisible to every
    other connection and to the schema. A dry run leaves even that out.
    """
    from . import o19roles  # imports this module; resolved lazily
    from .util import log
    src, arch = src_schema, arch_schema
    problems = []
    problems.extend(unknown_manifest_classes(o19map_schema.TABLES))
    log("checks before the copy: saved forms and billing files")
    problems.extend(o19billing.precheck(query, src, dst_info, src_info, effective,
                                      province=ctx.get("province", "on")))
    unlinked = []
    problems.extend(o19forms.precheck(plain, src, src_info, dst_info, o19map_schema.TABLES,
                                      ctx.get("province", "on"), unlinked))
    if ctx.get("state_dir"):
        from . import o19import  # imports this module; resolved lazily
        path = os.path.join(ctx["state_dir"], o19forms.UNLINKED)
        o19import.write_private(path, "\n".join(unlinked or ["clean"]) + "\n")
        if unlinked:
            problems.append("The saved forms with these links are named, with form number and patient number, in "
                            + path + ". A person has to decide about each of them before a new export: a form "
                            "is not imported without its patient, and no --accept option changes this")
    from . import o19editions, o19split
    problems.extend(o19editions.precheck(plain, src, src_info, dst_info, o19map_schema.TABLES))
    problems.extend(o19split.precheck(plain, src, ctx.get("target_db"), src_info, dst_info))
    for table in o19forms.KEYS:
        if repairs.get(table):
            problems.append(table + ": native form history cannot be rewritten by charset repair")
    # only a ranked COPY applies the rule: a merge never builds the
    # helper, so a Consent entry of any other shape is refused too
    consent = effective.get(CONSENT_TABLE)
    if consent and not (consent["class"] == "copy"
                        and consent_live_ranked(consent)):
        problems.append(
            "{0}: the manifest's entry does not carry the one-live-record "
            "rule (a copy reading `deleted` from {1}.{2}). Imported "
            "without it, a consent deleted in OSCAR 19 would arrive live "
            "and one with no recorded decision as an opt-in. The installed "
            "carlos-emr manifest and carlos-ctl are incompatible for this "
            "import. Install the fixed package pair; unchanged package "
            "files can also carry this older mapping".format(
                CONSENT_TABLE, arch, consent_live_table()))
    if admin_user == o19map_schema.SEED_USER_NAME:
        problems.append("--admin-user must not be the seeded login '{0}'"
                        .format(admin_user))
    elif admin_user and "security" in src_info and int(plain(
            admin_user_conflicts_sql(src, admin_user))[0][0]):
        problems.append("--admin-user '{0}' is already a clinic login in "
                        "the dump (security.user_name is unique) — choose "
                        "another name".format(admin_user))
    log("checks before the copy: columns, numbers and dates of {0} tables, which can take long".format(len(effective)))
    for table in sorted(effective):
        entry = effective[table]
        if table not in dst_info:
            problems.append("{0}: missing from target schema".format(table))
            continue
        # a manifest column the target lacks (a manifest built against a
        # different Flyway level than the one installed) would be a bare
        # KeyError inside the copy loop, after the seed block wrote
        absent = [c for c in entry.get("cols", []) if c not in dst_info[table]]
        if absent:
            problems.append("{0}: manifest column(s) not in the target "
                            "schema: {1}".format(table, ", ".join(absent)))
            continue
        # a column the adaptive rule fills, declared on this target so
        # that a value would change, or generated, so that the copy
        # cannot write it at all (adaptive_target_refusal)
        problems.extend(adaptive_target_refusals(table, entry,
                                                 dst_info[table]))
        gone = missing_merge_keys(entry, src_info[table])
        if gone:
            problems.append(
                "{0}: merge key column(s) absent from this dump: {1}. A "
                "merge is an anti-join on the natural key; merging on a "
                "partial key would fold distinct rows together or append "
                "duplicates. Re-export from a patch level that has them."
                .format(table, ", ".join(gone)))
        required = missing_required_columns(entry, dst_info[table])
        if required:
            problems.append(
                "{0}: NOT NULL target column(s) without default or "
                "value_exprs: {1}".format(table, ", ".join(required)))
        if not preflighted:
            problems.extend(width_problems(query, table, entry, src, dst_info[table], src_info[table],
                                           repairs.get(table), verified=ctx.get("verified_width_sql"),
                                           diagnostics=ctx.get("diagnostics"), target_schema=ctx.get("target_db")))
        words = set()
        for col, sql in coercion_precheck_sql(
                table, entry, src, dst_info[table], src_info[table]):
            n = int(query(sql)[0][0])
            if n:
                words.add(col)
                problems.append(
                    "{0}.{1}: {2} non-numeric value(s) in a column CARLOS "
                    "stores as a number — the copy would store 0 for them; "
                    "curate a value_exprs entry or fix the source"
                    .format(table, col, n))
        # a column with words is reported above; to compare a word as a number only fails with a server warning
        for col, n in counted(query, [check for check in numeric_capacity_precheck_sql(
                table, entry, src, dst_info[table], src_info[table],
                repairs.get(table)) if check[0] not in words]):
            if n:
                problems.append("{0}.{1}: {2} value(s) exceed the target numeric range, scale or precision — refusing a lossy conversion"
                                .format(table, col, n))
        for col, n in counted(query, temporal_capacity_precheck_sql(
                table, entry, src, dst_info[table], repairs.get(table))):
            if n:
                problems.append("{0}.{1}: {2} value(s) exceed the target temporal range or precision — refusing a lossy conversion"
                                .format(table, col, n))
    # the roles post-step's own preconditions, predicted from staging (the
    # tables involved are id-intact copies): refuse here, before the first
    # write, rather than after the whole copy
    # every plain-client statement interpolates values with backslash
    # escaping; a server mode that disables it (or ANSI_QUOTES) would turn
    # a quoted clinic value into SQL. The ETL executor pins only
    # NO_AUTO_VALUE_ON_ZERO, preserving normal backslash escaping;
    # the plain client runs under the server's own, so it is checked once
    mode = plain("SELECT @@SESSION.sql_mode")[0][0].upper()
    for flag in ("NO_BACKSLASH_ESCAPES", "ANSI_QUOTES"):
        if flag in mode:
            problems.append("the server's sql_mode carries {0}; the import "
                            "quotes clinic values with backslash escapes "
                            "and refuses to run under it — clear it for "
                            "the import".format(flag))
    if not preflighted:
        problems.extend(login_problems(ctx, plain, src, src_info))
    if ctx.get("role_templates") and "secRole" in src_info:
        stage_roles = [r[0] for r in plain(
            "SELECT role_name FROM `{0}`.secRole".format(src))]
        stage_rows = plain("SELECT roleUserGroup, objectName, privilege, "
                           "priority FROM `{0}`.secObjPrivilege".format(src))
        customs = o19roles.custom_roles(
            stage_roles, stage_rows, o19map_schema.STOCK_ROLE_NAMES)
        problems.extend(o19roles.validate_role_templates(
            ctx["role_templates"], customs, o19map_schema.STOCK_ROLE_NAMES))
    log("checks before the copy: names and sizes of the columns that the archive adds")
    # every name requirement B is about to create, checked before the
    # first write: an ALTER or CREATE that overflows MySQL's identifier
    # limit halfway through the loop would leave a half-preserved import
    preserved = [t for t in src_info
                 if o19map_schema.TABLES.get(t, {}).get("class",
                                                        "unknown")
                 in PRESERVED_CLASSES + ("unknown",)]
    plans = {t: archived_column_plan(
        effective.get(t, o19map_schema.TABLES[t]), src_info[t])
        for t in sorted(effective)}
    problems.extend(oversized_preserved_names(
        src_info, preserved,
        {t: [c for c, _target, _type in p] for t, p in plans.items()}))
    # ... and a fork table carrying one of the helper suffixes would be
    # preserved under a helper's own name
    problems.extend(reserved_helper_names(src_info))
    # ... and the OTHER ceiling: an identifier that fits can still be a
    # column the row has no room for
    for table in sorted(plans):
        if table in dst_info:
            wide = oversized_rows(table, dst_info[table], plans[table])
            if wide:
                problems.append(wide)
    if not preflighted:
        problems.extend(twin_capacity_problems(
            query, ctx["target_db"], plans, dst_info))
    return problems


def twin_capacity_problems(query, dst_schema: str,
                           plans: Dict[str, list],
                           dst_info: Dict[str, Dict[str, dict]]
                           ) -> List[str]:
    """Ask the server, before the first write, whether every table can
    actually take its `import_archived_` columns.

    `oversized_rows` predicts one ceiling arithmetically. It is not the
    only one: a BC clinic's formRourke2009 adds 288 narrow columns to a
    1227-column table -- nowhere near the row-byte limit -- and the
    server refuses on the TABLE DEFINITION size instead, part-way
    through, after the live table has already taken 169 of them.

    A table the manifest rules twin-exempt has an empty plan and never
    reaches here, which is the point: the exemption is a curated ruling,
    and every OTHER table that will not fit is refused rather than
    quietly demoted to shadow-only preservation."""
    problems: List[str] = []
    for table in sorted(plans):
        if table not in dst_info:
            continue
        sql = archived_twin_probe_sql(table, dst_schema, plans[table],
                                      dst_info[table])
        if sql is None:
            continue
        try:
            query(sql)
        except Exception as exc:                      # noqa: BLE001
            if twin_capacity_error(exc):
                problems.append(
                    "{0}: the target table cannot take the {1} "
                    "`import_archived_` column(s) this import would add "
                    "to it -- the server refuses the definition ({2}). "
                    "Nothing has been written. Either narrow or remove "
                    "these columns in the source and re-export, or add "
                    "the table to ARCHIVE_TWINS_EXEMPT in "
                    "overrides_schema.py and regenerate, which preserves "
                    "its values in o19_archive only and says so in the "
                    "report.".format(
                        table, len(plans[table]),
                        _query_reason(exc)))
            else:
                problems.append(
                    "{0}: the `import_archived_` columns could not be "
                    "checked against the target ({1})".format(
                        table, _query_reason(exc)))
    return problems


def enum_fallback_lines(query, src_schema: str, arch_schema: str,
                        dst_info: Dict[str, Dict[str, dict]],
                        effective: Dict[str, dict],
                        repairs: Dict[str, set]) -> List[str]:
    """Report lines for values that will fall to their column default.

    A value outside the target enum set is stored as the column default
    rather than refused -- an OSCAR 19 clinic accumulates twenty years of
    enum drift, and refusing would block every import. Counting them up
    front is what keeps that substitution visible to the operator.
    """
    src, arch = src_schema, arch_schema
    enum_lines: List[str] = []
    enum_lines = []
    for table in sorted(effective):
        for col, sql in enum_fallback_count_sql(
                table, effective[table], src, dst_info[table],
                repairs.get(table), arch):
            n = int(query(sql)[0][0])
            if n:
                enum_lines.append(
                    "{0}.{1}: {2} value(s) outside the CARLOS enum set fall "
                    "to the column default ({3})".format(
                        table, col, n,
                        enum_fallback(dst_info[table][col],
                                      enum_values(dst_info[table][col]
                                                  ["column_type"]))))
    return enum_lines


class EtlRun(object):
    """The state one P4 table pass shares between its per-class steps.

    run_etl() owns the phase's control flow; the etl_* step functions
    below own one table-class decision each. Threading this object rather
    than twenty positional arguments is not merely brevity: the ledger
    (``progress``), the running ``counts`` and the per-class report lists
    are shared MUTABLE objects, so a step records its finding into the
    very list run_etl renders at the end. A step handed copies would lose
    every line it wrote.

    Bound once, in run_etl, after the pre-checks have passed and the
    target introspection is final.
    """

    def __init__(self, ctx, progress, src_info, dst_info, effective,
                 repairs, admin_user, admin_pn, seed_group,
                 tolerated_tables, counts, kept, absent_tables):
        self.query = ctx["query_etl"]      # carries the session prelude
        self.plain = ctx["query"]
        self.diagnostics = ctx.get("diagnostics")
        self.src = ctx["src_schema"]
        self.dst = ctx["target_db"]
        self.arch = ctx["archive_schema"]
        self.state_dir = ctx["state_dir"]
        self.review_consent_now = ctx.get("review_consent_now", False)
        self.report = ctx["report"]
        self.progress = progress
        self.src_info = src_info
        self.dst_info = dst_info
        self.effective = effective
        self.repairs = repairs
        self.admin_user = admin_user
        self.admin_pn = admin_pn
        self.seed_group = seed_group
        self.tolerated_tables = tolerated_tables
        self.counts = counts
        self.absent_tables = absent_tables
        self.kept = kept
        self.idmap_lines = kept.setdefault("idmap", [])
        self.fk_lines = kept.setdefault("fk", [])
        self.drop_lines = kept.setdefault("drop", [])
        self.reference_lines = kept.setdefault("reference", [])
        self.merge_lines = kept.setdefault("merge", [])
        # carlos issue #6479 D: per merge table, the clinic rows that
        # differ from the live CARLOS row on their key. Counts only in the
        # ledger; the keys go to MERGE_DIFFERENCES_FILE, rebuilt on every
        # pass (they are re-derived, read-only, from the pre-merge
        # snapshot), never into the ledger or the report.
        self.differing_lines = kept.setdefault("merge_differing", [])
        self.differing_keys: Dict[str, List[str]] = {}
        self.archived_col_lines = kept.setdefault("archived_cols", [])
        self.twin_exempt_lines = kept.setdefault("twin_exempt", [])
        self.shadow_notes = kept.setdefault("shadow", [])
        self.consent_lines = kept.setdefault("consent", [])


def etl_absent_table(run: 'EtlRun', table: str, cls: str) -> None:
    """A table the manifest knows but this dump does not carry.

    Patch-level variance, not an error -- but never silent: a seeded
    table left alone would keep CARLOS's seed rows standing in for the
    clinic's. absent_table_plan() decides whether those rows are cleared
    and what the operator is told; this step only executes that plan."""
    query, dst = run.query, run.dst
    state_dir, progress = run.state_dir, run.progress
    dst_info, tolerated_tables = run.dst_info, run.tolerated_tables
    absent_tables = run.absent_tables
    # not in this dump (patch-level variance): said so, because a
    # seeded table then keeps CARLOS's seed rows in the clinic's
    # place
    do_clear, line = absent_table_plan(
        table, cls, tolerated_tables, table in dst_info,
        bool(progress["tables"].get(table, {}).get(
            "absent_cleared")))
    if do_clear:
        query("DELETE FROM `{0}`.`{1}`".format(dst, table))
        progress["tables"].setdefault(
            table, {})["absent_cleared"] = True
        save_progress(state_dir, progress)
    if line is not None:
        absent_tables.append(line)


def etl_reference_table(run: 'EtlRun', table: str, tstate: dict) -> None:
    """CARLOS's own reference rows win -- the clinic's are still kept."""
    query, plain = run.query, run.plain
    src, arch = run.src, run.arch
    state_dir, progress = run.state_dir, run.progress
    counts, reference_lines = run.counts, run.reference_lines
    # CARLOS's own reference rows win, but the clinic's are not
    # thrown away: they go to o19_archive so a curated local code
    # can still be found afterwards. No live twin -- the table
    # exists in CARLOS already, holding CARLOS's rows.
    counts["reference"] += 1
    if not tstate.get("done"):
        for sql in archive_statements(table, src, arch):
            query(sql)
        tstate["done"] = True
        save_progress(state_dir, progress)
    n = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
        src, table))[0][0])
    line = ("{0}: {1} row(s) kept at {2}.{0} (CARLOS reference "
            "data wins in the live table)".format(table, n, arch))
    if n and line not in reference_lines:
        reference_lines.append(line)


def etl_drop_table(run: 'EtlRun', table: str, tstate: dict) -> None:
    """Removed-module infrastructure: no live home, never destroyed."""
    query, plain = run.query, run.plain
    src, dst, arch = run.src, run.dst, run.arch
    state_dir, progress = run.state_dir, run.progress
    counts, drop_lines = run.counts, run.drop_lines
    # NOT report-only any more: these rows used to be counted and
    # then destroyed with the staging schema at --cleanup. They
    # are removed-module infrastructure CARLOS has no home for,
    # which is a reason not to give them a live table of their
    # own -- not a reason to delete the clinic's only copy.
    counts["drop"] += 1
    n = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
        src, table))[0][0])
    if n and not tstate.get("done"):
        for sql in preserve_statements(table, src, arch, dst):
            query(sql)
        tstate["done"] = True
        save_progress(state_dir, progress)
    line = ("{0}: {1} row(s) not migrated (removed module "
            "infrastructure); preserved at {2}.{0} and {3}.{4}"
            .format(table, n, arch, dst, archived_table(table)))
    if n and line not in drop_lines:
        drop_lines.append(line)


def etl_archive_table(run: 'EtlRun', table: str, tstate: dict) -> None:
    """An O19-only table: preserved whole, both as the o19_archive
    verification copy and as the live import_archived_ twin."""
    query = run.query
    src, dst, arch = run.src, run.dst, run.arch
    state_dir, progress = run.state_dir, run.progress
    counts = run.counts
    # counted from the ledger, so a resumed run reports the same
    # figure as the first
    if tstate.get("done"):
        counts["archive"] += 1
        return
    for sql in preserve_statements(table, src, arch, dst):
        query(sql)
    tstate["done"] = True
    save_progress(state_dir, progress)
    counts["archive"] += 1


def etl_archived_columns(run: 'EtlRun', table: str, entry: dict,
                         tstate: dict, dcols: Dict[str, dict]) -> dict:
    """Requirement B's column half: give every unmapped source column a
    live home, and return the entry that names it.

    ``dcols`` is updated IN PLACE on purpose -- copy_statement indexes
    dst_cols[c] unconditionally, so a column ALTERed in here after the
    introspection at the top of run_etl would otherwise be a KeyError
    mid-import."""
    query, dst = run.query, run.dst
    state_dir, progress = run.state_dir, run.progress
    src_info = run.src_info
    archived_col_lines = run.archived_col_lines
    if entry.get("archive_twins") is False:
        # the manifest rules this table's live twins impossible. Say so
        # HERE rather than letting the report simply not mention it: an
        # operator reading "columns preserved on the live table" and not
        # finding this one would reasonably conclude nothing was dropped
        # from it.
        # the two populations land in DIFFERENT archive tables, and an
        # operator sent to the wrong one finds nothing: the manifest's
        # curated `dropped` columns go to `<table>__dropped`, a clinic
        # fork's unknown columns to `<table>__unknown_cols`
        dropped = sorted(entry.get("dropped", {}))
        unknown = sorted(unknown_columns(entry, src_info[table]))
        if (dropped or unknown) and not tstate.get("twin_exempt_reported"):
            parts = []
            for cols, shadow in ((dropped, "__dropped"),
                                 (unknown, "__unknown_cols")):
                if not cols:
                    continue
                # named, but not all 288 of them on one line: the archive
                # table is the list, and a report an operator cannot read
                # is not a report
                shown = ", ".join(cols[:8])
                if len(cols) > 8:
                    shown += ", ... ({0} more)".format(len(cols) - 8)
                parts.append("{0} column(s) in `o19_archive`.`{1}{2}` -- "
                             "{3}".format(len(cols), table, shadow, shown))
            run.twin_exempt_lines.append(
                "{0}: {1}".format(table, "; ".join(parts)))
            tstate["twin_exempt_reported"] = True
            save_progress(run.state_dir, run.progress)
        return entry
    col_plan = archived_column_plan(entry, src_info[table])
    if col_plan:
        for sql in add_archived_column_statements(
                table, dst, col_plan, dcols):
            query(sql)
        if not tstate.get("archived_cols_added"):
            archived_col_lines.append(
                "{0}: {1}".format(table, ", ".join(
                    "{0} -> {1}".format(src_col, target)
                    for src_col, target, _t in col_plan)))
            tstate["archived_cols_added"] = True
            save_progress(state_dir, progress)
        # the introspected shape must agree with what the copy is
        # about to name, whether the ALTER ran now or on an earlier
        # attempt of this same run
        for src_col, target, _ctype in col_plan:
            dcols.setdefault(target, dict(src_info[table][src_col],
                                          nullable=True))
        entry = with_archived_columns(entry, col_plan)
    return entry


def etl_merge_table(run: 'EtlRun', table: str, entry: dict, tstate: dict,
                    dcols: Dict[str, dict], repaired) -> None:
    """Anti-join the clinic's rows onto CARLOS's seeded ones, then archive
    the clinic's whole staging table -- policy is a reason not to make a
    rejected row live, not a reason to leave it nowhere."""
    query, plain = run.query, run.plain
    src, dst, arch = run.src, run.dst, run.arch
    state_dir, progress = run.state_dir, run.progress
    counts, merge_lines = run.counts, run.merge_lines
    idmap_lines = run.idmap_lines
    if not tstate.get("done"):
        # Validate the stock rule before writing or checkpointing the merge.
        clinic_wins = clinic_wins_statement(
            table, entry, src, dst, dcols, repaired, arch)
        # counted BEFORE the insert and kept in the ledger: after
        # the merge every staging row has a target twin (its own
        # included), so nothing can tell afterwards which rows
        # the CARLOS seed rejected
        # Recorded ONCE, and persisted before the insert. A
        # crash after the merge but before the checkpoint
        # re-enters this branch, and by then every staging row
        # has a target twin -- its own included -- so a recount
        # would report the whole table as seed-overridden and
        # the operator's report would say the clinic lost
        # everything on it. Saving without the guard is not
        # enough: the resumed run would overwrite the saved
        # figure with that recount before ever reading it.
        if "overridden" not in tstate:
            tstate["overridden"] = int(query(
                merge_overridden_count_sql(
                    table, entry, src, dst, dcols, arch))[0][0])
            save_progress(state_dir, progress)
        # The target AS IT WAS, kept before the insert for the same
        # reason as `overridden`: afterwards a seed row and an appended
        # clinic row are both just live rows, and P7 could not tell them
        # apart to check either claim. Its flag is saved BEFORE the
        # insert, so a crash between the two does not let a resumed run
        # re-snapshot a table that already holds appended rows and call
        # the clinic's own data "the seed".
        if not tstate.get("preseeded"):
            for sql in archive_statements(table, dst, arch,
                                          preseed_table(table)):
                query(sql)
            tstate["preseeded"] = True
            save_progress(state_dir, progress)
        query(merge_statement(table, entry, src, dst, dcols,
                              repaired, arch))
        # rows the merge kept CARLOS's copy of never passed
        # through that insert; their archived columns are filled
        # by joining on the same natural key
        backfill = archived_backfill_statement(
            table, entry, src, dst, dcols, arch)
        if backfill:
            query(backfill)
        # where the clinic's row is not a stock OSCAR row, its values win
        # over the seed row's on the manifest's `clinic_wins` columns
        # (carlos issue #6479 A); the pre-merge snapshot confines the
        # UPDATE to seed rows
        if clinic_wins:
            query(clinic_wins)
            tstate["clinic_won"] = int(query(clinic_wins_count_sql(
                table, entry, src, dst, dcols, arch))[0][0])
            save_progress(state_dir, progress)
        # the id map is rebuilt with every (re)merge so child
        # tables always read a map matching the target's ids
        for sql in idmap_statements(table, entry, src, dst, arch,
                                    dcols):
            query(sql)
        if entry.get("surrogate_pk"):
            changed = int(query(idmap_changed_count_sql(
                table, arch))[0][0])
            if changed:
                idmap_lines.append(
                    "{0}: {1} row(s) received a new id (map in "
                    "{2}.{3})".format(table, changed, arch,
                                      idmap_table(table)))
                save_progress(state_dir, progress)
        tstate["done"] = True
        save_progress(state_dir, progress)
    # The clinic's whole staging table goes to o19_archive, with
    # no live twin (the live table exists and holds the merged
    # result). A merge keeps CARLOS's row on a shared natural
    # key, so the clinic's other columns on that key -- an edited
    # encounter template, a local fee on a seeded billing code,
    # a customised measurement instruction -- are dropped by
    # policy. Policy is a reason not to make them live, not a
    # reason to leave them nowhere once --cleanup drops staging.
    n = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
        src, table))[0][0])
    if n and not tstate.get("archived"):
        for sql in archive_statements(table, src, arch):
            query(sql)
        tstate["archived"] = True
        save_progress(state_dir, progress)
    overridden = tstate.get("overridden") or 0
    won = tstate.get("clinic_won") or 0
    if n and overridden and won:
        line = ("{0}: {1} of {2} clinic row(s) share a key with CARLOS's "
                "row; on {3} key(s) the clinic's own row is not a stock "
                "OSCAR row, and its {4} replaced CARLOS's; all {2} "
                "preserved at {5}.{0}".format(
                    table, overridden, n, won,
                    ", ".join(clinic_wins_columns(entry, dcols)), arch))
    elif n and overridden:
        line = ("{0}: {1} of {2} clinic row(s) kept CARLOS's row "
                "on the shared key; all {2} preserved at {3}.{0}"
                .format(table, overridden, n, arch))
    else:
        line = None
    if line and line not in merge_lines:
        merge_lines.append(line)
    if n and overridden:
        etl_merge_differences(run, table, entry, dcols, repaired)
    counts["merge"] += 1
    counts["merge_overridden"] += overridden


#: The private file listing, per merge table, the clinic rows that differ
#: from the live CARLOS row on their key (carlos issue #6479 D), for the
#: clinic to review and sign off. Private (0600) because a merge key can
#: name a provider (`property`, `secObjPrivilege`); the report carries
#: only the counts.
MERGE_DIFFERENCES_FILE = "merge-differences.txt"


def etl_merge_differences(run: 'EtlRun', table: str, entry: dict,
                          dcols: Dict[str, dict], repaired) -> None:
    """Count and name the clinic rows of one merge table that differ from
    the CARLOS row that won their key.

    Read-only and re-derived on every pass from the pre-merge snapshot,
    so a resumed run lists every table, not only the ones it merged. A
    failed query is recorded as such in the file and the report: the
    import is not refused for a review list it could not build."""
    sql = merge_differing_sql(table, entry, run.src, run.dst, dcols,
                              run.arch, repaired)
    if not sql:
        return
    prefix = "{0}: ".format(table)
    run.differing_lines[:] = [x for x in run.differing_lines
                              if not x.startswith(prefix)]
    keys = list(entry["merge_keys"])
    try:
        rows = run.plain(merge_differing_sql(
            table, entry, run.src, run.dst, dcols, run.arch, repaired,
            select=merge_differing_projection(entry)))
    except Exception as exc:                          # noqa: BLE001
        run.differing_lines.append(
            "{0}differing rows could not be listed ({1})".format(
                prefix, _query_reason(exc)))
        run.differing_keys[table] = ["{0}(keys unavailable: {1})".format(
            prefix, _query_reason(exc))]
        return
    if not rows:
        return
    run.differing_lines.append(
        "{0}{1} clinic row(s) on a key CARLOS also holds differ from the "
        "live row in a copied value (keys in {2})".format(
            prefix, len(rows), MERGE_DIFFERENCES_FILE))
    run.differing_keys[table] = [
        "{0}(".format(prefix) + ", ".join(
            "{0}={1}".format(k, v) for k, v in zip(keys, row)) + ")"
        for row in rows]


def write_merge_differences(state_dir: str,
                            differing: Dict[str, List[str]]) -> Optional[str]:
    """Write MERGE_DIFFERENCES_FILE (0600) from this pass's lists, or
    remove a stale one when nothing differs. Returns the path written."""
    path = os.path.join(state_dir, MERGE_DIFFERENCES_FILE)
    if not differing:
        if os.path.exists(path):
            os.unlink(path)
        return None
    body = ["# Clinic rows of OSCAR 19 merge tables whose values differ "
            "from the CARLOS row",
            "# that is live on the same key. The live row is CARLOS's "
            "(or, for a clinic-customised",
            "# appointment status, the clinic's own); the clinic's row is "
            "in o19_archive.<table>.",
            "# Review each one and re-apply the customisations to keep "
            "after go-live.", ""]
    for table in sorted(differing):
        body.extend(differing[table])
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # the mode argument applies to a NEW file only
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(body) + "\n")
    return path


def etl_other_answers(run: 'EtlRun', table: str, copied: str, tstate: dict) -> None:
    """Archive the answers that the copy leaves out, before the copy (o19forms.copied_rows)."""
    if "archived_rows" in tstate:
        return
    others = o19forms.other_answers(run.plain, run.src, o19map_schema.TABLES, run.src_info)
    if others:
        for sql in preserve_statements(table, run.src, run.arch, run.dst, "NOT " + copied):
            run.query(sql)
        run.kept["form_answers"] = [
            "{0}: {1} answer(s) {2}, preserved at {3}.{0} and {4}.{5}".format(
                table, count, what, run.arch, run.dst, archived_table(table)) for count, what in others]
    tstate["archived_rows"] = sum(count for count, _ in others)
    save_progress(run.state_dir, run.progress)


def etl_copy_table(run: 'EtlRun', table: str, entry: dict, tstate: dict,
                   dcols: Dict[str, dict], repaired) -> None:
    """Copy a table id-intact, in one statement or in id-range windows.

    The windowed path is resumable at window granularity: any window may
    have committed without its checkpoint, so a run that has touched this
    table before re-deletes its first unconfirmed window before
    re-inserting it."""
    from .util import die
    query, plain = run.query, run.plain
    src, dst, arch = run.src, run.dst, run.arch
    state_dir, progress = run.state_dir, run.progress
    counts, seed_group = run.counts, run.seed_group
    admin_user, admin_pn = run.admin_user, run.admin_pn
    diagnostics = getattr(run, "diagnostics", None)
    context = (_table_diagnostic(src, table, dst, table, entry, run.src_info[table], dcols, entry["cols"], arch)
               if diagnostics else {})
    insert_context = context
    if diagnostics:
        supplied = [col for col, _ in primitive_supplied_columns(entry, dcols)]
        if supplied:
            insert_context = dict(context, supplied_target_columns=supplied)
    target = {"target_schema": dst, "target_table": table}
    source = {"source_schema": src, "source_table": table}

    def operation(name, window=None, *, fields=None, scope=None):
        return o19debug.operation(diagnostics, "P4", name, context if fields is None else fields,
                                  entry.get("chunk_by"), window, tstate.get("done_through"), scope=scope)

    chart = o19chart.HISTORY in entry
    if chart:
        with operation("preserve original chart before active copy", fields=source, scope="whole table"):
            if o19chart.capture(run, table, entry, tstate, dcols, repaired):
                tstate["done"] = True
                save_progress(state_dir, progress)
                counts["copy"] += 1
                return
    elif entry.get("native_form") == o19forms.RULE:
        # Precheck admits only a single-statement native copy.
        # Never use the generic retry DELETE for clinical histories.
        copied = o19forms.copied_rows(table, entry, src)
        if copied and table == o19forms.ROURKE[1]:
            with operation("archive answers outside the copy", fields=source, scope="whole table"):
                etl_other_answers(run, table, copied, tstate)
        if not tstate.get("done"):
            with operation("verify native target before checkpoint", fields=target, scope="whole table"):
                try:
                    committed = o19forms.committed_copy(
                        plain, src, dst, table, run.src_info[table], tstate.get("started"), copied,
                        destination=dcols)
                except ValueError as exc:
                    raise QueryError(str(exc)) from exc
            if committed:
                tstate["done"] = True
                save_progress(state_dir, progress)
                counts["copy"] += 1
                return
    if not hasattr(run, "copy_primary_keys"):
        with operation("read target primary keys", fields={"target_schema": dst}, scope="schema metadata"):
            run.copy_primary_keys = primary_key_columns(plain, dst)
    key = run.copy_primary_keys.get(table) or []
    pairable = bool(key) and all(column in entry["cols"] and column in dcols for column in key)
    if chart and (not pairable or [col.lower() for col in key] != ["id"] or entry.get("chunk_by")
                  or table in seed_group or entry.get("replace_seed")):
        raise QueryError(f"{table}: chart import requires one unseeded ID-keyed copy")
    if entry.get(o19billing.GENERATION_FILES) and (not pairable or key != ["id"]):
        raise QueryError(table + ": file-backed billing generations require the primary key id")
    if (not pairable and not entry.get("replace_seed")
            and table not in seed_group and not tstate.get("started")):
        with operation("count target rows before replacement", fields=target, scope="whole table"):
            before = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(dst, table))[0][0])
        if before:
            # A refusal must not grant the retry permission to delete these
            # rows. Check before either branch persists its started marker.
            raise QueryError("{0}: keyless target already holds rows without a declared replacement policy; refusing before copy".format(table))

    def insert_and_verify(window=None):
        before = None
        if not pairable:
            with operation("count target rows before copy", fields=target, scope="whole table"):
                before = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(dst, table))[0][0])
        scope = "retained billing rows" if entry.get(o19billing.GENERATION_FILES) else "whole table"
        with operation("insert copied rows", window, fields=insert_context, scope=scope):
            query(copy_statement(table, entry, src, dst, dcols, repaired, window, arch))
        if pairable:
            with operation("verify copied values before checkpoint", window, scope=scope) as observed:
                n = int(query(copy_value_mismatch_sql(table, entry, src, dst, dcols, key,
                    repaired, arch, include_missing=True, window=window))[0][0])
                if observed is not None:
                    observed["mismatched_rows"] = n
                if n:
                    raise QueryError("{0}: {1} copied row(s) differ from their declared values; no completion checkpoint recorded".format(table, n))
            return
        condition = (" WHERE s.`{0}` > {1} AND s.`{0}` <= {2}".format(entry["chunk_by"], *window)
                     if window else "")
        with operation("count source rows for copy verification", window, fields=source, scope="whole table"):
            expected = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}` s{2}".format(src, table, condition))[0][0])
        with operation("count target rows after copy", fields=target, scope="whole table"):
            after = int(plain("SELECT COUNT(*) FROM `{0}`.`{1}`".format(dst, table))[0][0])
        compare_values = before == 0 or window is not None
        check = "verify copied values before checkpoint" if compare_values else "verify copied row count before checkpoint"
        with operation(check, window, scope="whole table") as observed:
            if observed is not None:
                observed.update(expected_rows=expected, inserted_rows=after - before)
            if after - before != expected:
                raise QueryError("{0}: copied row count differs before checkpoint".format(table))
            if compare_values:
                failures = copy_multiset_parity(plain, table, entry, src, dst, dcols, repaired, arch,
                                               window=window)
                if observed is not None:
                    observed["mismatch_checks"] = len(failures)
                if failures:
                    raise QueryError("{0}: {1}; no completion checkpoint recorded".format(table, "; ".join(failures)))
    if entry.get("chunk_by"):
        chunk = entry["chunk_by"]
        with operation("find copy range", fields=source, scope="range discovery"):
            lo, hi = chunk_bounds(plain, src, table, chunk)
        # a table this run has touched before (any window, even
        # the first one, may have committed without its
        # checkpoint) clears its first unconfirmed window
        resumed = bool(tstate.get("started"))
        done_through = tstate.get("done_through", lo - 1)
        # bounded BEFORE the window list is built AND before the
        # replace_seed DELETE below — see chunk_span_refusal
        refusal = chunk_span_refusal(table, entry["chunk_by"],
                                     lo, hi)
        if refusal:
            die(refusal)
        if not tstate.get("started"):
            if entry.get("replace_seed"):
                # the unchunked branch does this too: the target
                # may already hold rows this copy would collide
                # with on its id-intact insert (`log` carries the
                # deploy's own audit rows). Once a window has
                # landed, `started` is set and this never re-runs.
                with operation("clear target seed rows", fields=target, scope="whole table"):
                    query("DELETE FROM `{0}`.`{1}`".format(dst, table))
            tstate["started"] = True
            save_progress(state_dir, progress)
        windows = chunk_windows(lo, hi)
        if len(windows) > 1000:
            # id-range windows, not row windows: a sparse id space
            # means many empty client invocations, not a hang
            warn("{0}: {1} id-range windows (sparse ids) — this "
                 "table takes a while".format(table, len(windows)))
        for window in windows:
            if window[1] <= done_through:
                continue
            if resumed:
                with operation("clear unconfirmed range on resume", window, fields=target):
                    query(window_delete_statement(table, entry, dst, window))
                resumed = False
            try:
                insert_and_verify(window)
            except (RuntimeError, ValueError, IndexError) as exc:
                raise range_error(table + window_label(chunk, window) + ": copy or verification failed", exc) from exc
            tstate["done_through"] = window[1]
            save_progress(state_dir, progress)
        tstate["done"] = True
    else:
        if not tstate.get("done"):
            if table in seed_group:
                with operation("clear replaceable target rows", fields=target):
                    query(seed_group_retry_delete(
                        table, dst, admin_user, admin_pn or "", dcols))
            elif not chart and entry.get("native_form") != o19forms.RULE and (
                    entry.get("replace_seed") or tstate.get("started")):
                with operation("clear replaceable target rows", fields=target, scope="whole table"):
                    query("DELETE FROM `{0}`.`{1}`".format(dst, table))
            tstate["started"] = True
            save_progress(state_dir, progress)
            insert_and_verify()
            tstate["done"] = True
    save_progress(state_dir, progress)
    counts["copy"] += 1


CONSENT_ACCEPT = "review-consent"
CONSENT_REVIEW = "consent-review.tsv"


def review_consent_changes(run: 'EtlRun') -> None:
    """Give the clinic its private, patient-level review before applying changed decisions."""
    from .o19import import durable_private_file, sha256_file
    from .util import die
    columns = run.src_info[CONSENT_TABLE]
    patient = consent_source_col(columns, "demographic_no") or "NULL"
    consent_type = consent_source_col(columns, "consent_type_id") or "NULL"
    rows = run.plain(
        f"SELECT s.id, {patient}, {consent_type}, r.prior_explicit, r.prior_optout, "
        f"r.prior_deleted, r.deleted, r.reason FROM `{run.src}`.`Consent` s "
        f"JOIN `{run.arch}`.`{consent_live_table()}` r ON r.id = s.id WHERE r.reason IS NOT NULL ORDER BY s.id")
    header = "consent_id\tpatient_id\tsource_consent_type_id\tprior_explicit\tprior_optout\tprior_deleted\tstored_deleted\treason"
    detail = [header] + ["\t".join(str(value) if value is not None else "NULL" for value in row) for row in rows]
    content = "\n".join(detail) + "\n"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    path = os.path.join(run.state_dir, CONSENT_REVIEW)
    review = run.progress.get("consent_review", {})
    presented = review.get("sha256") == digest and os.path.isfile(path) and sha256_file(path) == digest
    if not presented:
        with durable_private_file(path) as stream:
            stream.write(content)
        run.progress["consent_review"] = {"sha256": digest, "approved": False}
        save_progress(run.state_dir, run.progress)
    elif review.get("approved"):
        return
    elif run.review_consent_now:
        review["approved"] = True
        save_progress(run.state_dir, run.progress)
        return
    die("Consent decisions require clinic privacy review. Inspect {0} in the private import state directory "
        "and resume with --accept {1} after the responsible reviewer approves.".format(CONSENT_REVIEW, CONSENT_ACCEPT))


def etl_consent_live(run: 'EtlRun', entry: dict, tstate: dict,
                     dcols: Dict[str, dict]) -> None:
    """Decide which Consent rows arrive live, before the copy reads the
    answer (consent_live_statements).

    Rebuilt whenever the copy has not been confirmed: a resumed run may
    be reading a restaged dump or a rebuilt id map, and the helper is
    derived from both. Once the copy is done it is left alone -- P7
    verifies the stored values against the helper THAT RAN."""
    from .util import die
    if tstate.get("done"):
        return
    query, src, arch = run.query, run.src, run.arch
    src_cols = run.src_info[CONSENT_TABLE]
    for sql in consent_live_statements(entry, src, arch, dcols, src_cols):
        query(sql)
    adrift = int(query(consent_live_coverage_sql(src, arch))[0][0])
    if adrift:
        # the copy would store such a row retired (its lookup falls to
        # 1), which is safe and still not what the clinic held
        die("{0}: the helper table {1}.{2} does not hold exactly one "
            "row for every staged row ({3} row(s) differ). Nothing was "
            "copied for this table. The staged dump must not change "
            "during an import: restore the pre-import snapshot and "
            "start over.".format(CONSENT_TABLE, arch,
                                 consent_live_table(), adrift))
    counted = dict(
        (what, int(query(sql)[0][0]))
        for what, sql in consent_live_count_sql(src, arch, src_cols))
    lines = [
        ("duplicate",
         "{0}: {1} live row(s) retired (deleted = 1) because the "
         "patient holds another live record of the same consent "
         "type; the record kept is the one CARLOS reads as deciding"),
        ("undecided",
         "{0}: {1} live row(s) with no recorded decision (optout "
         "NULL) retired (deleted = 1) and stored as opt-outs"),
        ("null_deleted",
         "{0}: {1} row(s) with no deleted flag (deleted NULL) stored "
         "as deleted, as CARLOS's own migration stores them: CARLOS "
         "reads only deleted = 0 as live"),
        ("not_live_undecided",
         "{0}: {1} row(s) that were not live and had no recorded "
         "decision (optout NULL) have optout stored as 1; they are "
         "stored as deleted"),
        ("legacy_deleted",
         "{0}: {1} row(s) deleted in OSCAR 19 stay deleted. This is a "
         "change: earlier versions of this import brought them in "
         "live"),
    ]
    # replaced, not appended: a resumed run counts again
    del run.consent_lines[:]
    for what, line in lines:
        if counted.get(what):
            run.consent_lines.append(
                line.format(CONSENT_TABLE, counted[what]))
    # "changed" (every row the helper gave a reason) has no line of its
    # own: it is what the pointer promises, and it also covers a NULL
    # `explicit` filled as implied, which no line above counts. A row
    # that only stays deleted has no reason and is not a change.
    if counted.get("changed"):
        review_consent_changes(run)
        run.consent_lines.append("Consent: clinic review accepted; patient-level decisions are in " + CONSENT_REVIEW)
        run.consent_lines.append(
            "{0}: what each changed row held before, and why it was "
            "changed, is kept in {1}.{2} (prior_explicit, prior_optout, "
            "prior_deleted, reason)".format(
                CONSENT_TABLE, arch, consent_live_table()))
    save_progress(run.state_dir, run.progress)


def etl_consent_check(run: 'EtlRun') -> None:
    """Refuse to go on if the target holds two live Consent rows for
    one patient and consent type (consent_live_duplicates_sql)."""
    from .util import die
    n = int(run.query(consent_live_duplicates_sql(run.dst))[0][0])
    if n:
        die("{0}: {1} patient/consent-type pair(s) hold more than one "
            "live row after the copy. CARLOS allows one "
            "(uq_consent_live_type), and reads an arbitrary one where "
            "there are more. Nothing was repaired: this is a defect in "
            "the import, not in the clinic's data -- restore the "
            "pre-import snapshot and report it."
            .format(CONSENT_TABLE, n))

    audit = "`{0}`.`Consent_migration_audit`".format(run.dst)
    helper = "`{0}`.`{1}`".format(run.arch, consent_live_table())
    # A resume may have completed the Consent table using a previous importer.
    changed = int(run.query("SELECT COUNT(*) FROM " + helper + " WHERE `reason` IS NOT NULL")[0][0])
    if changed:
        review_consent_changes(run)
        run.query("INSERT INTO {0} (consent_id, migration, reason, prior_explicit, prior_optout, prior_deleted) "
                  "SELECT r.id, 'o19-import', r.reason, r.prior_explicit, r.prior_optout, r.prior_deleted "
                  "FROM {1} r JOIN `{2}`.`Consent` c ON c.id = r.id WHERE r.reason IS NOT NULL "
                  "AND NOT EXISTS (SELECT 1 FROM {0} a WHERE a.consent_id = r.id "
                  "AND a.migration = 'o19-import' AND a.reason = r.reason)".format(audit, helper, run.dst))
        missing = int(run.query("SELECT COUNT(*) FROM {1} r WHERE r.reason IS NOT NULL AND NOT EXISTS "
                                "(SELECT 1 FROM {0} a WHERE a.consent_id = r.id AND a.migration = 'o19-import' "
                                "AND a.reason = r.reason AND a.prior_explicit <=> r.prior_explicit "
                                "AND a.prior_optout <=> r.prior_optout AND a.prior_deleted <=> r.prior_deleted)"
                                .format(audit, helper))[0][0])
        if missing:
            die("Consent: the EMR audit does not match the reviewed source for {0} row(s).".format(missing))


def etl_post_copy(run: 'EtlRun', table: str, entry: dict, base_entry: dict,
                  tstate: dict, dcols: Dict[str, dict]) -> None:
    """What every copied or merged table owes the operator afterwards:
    the dangling foreign keys the id maps could not resolve, and the
    o19_archive shadow captures of the columns CARLOS has no home for."""
    query, report = run.query, run.report
    src, arch = run.src, run.arch
    state_dir, progress = run.state_dir, run.progress
    src_info, counts = run.src_info, run.counts
    fk_lines, shadow_notes = run.fk_lines, run.shadow_notes
    # dangling foreign keys the id maps could not resolve
    if entry.get("fk_remap") and not tstate.get("fk_reported"):
        for col, parent, sql in fk_unmapped_count_sql(table, entry, src,
                                                      arch):
            n = int(query(sql)[0][0])
            if n:
                fk_lines.append(
                    "{0}.{1}: {2} row(s) referenced a {3} id that does "
                    "not exist in the source ({4})".format(
                        table, col, n, parent,
                        dangling_fk_disposition(dcols[col])))
        tstate["fk_reported"] = True
        save_progress(state_dir, progress)

    # shadow-capture dropped columns alongside the copy
    if base_entry.get("dropped") and not tstate.get("shadow_done"):
        for sql in shadow_statements(table, base_entry, src, arch,
                                     src_info[table], shadow_notes):
            query(sql)
        tstate["shadow_done"] = True
        save_progress(state_dir, progress)
    # ... and vendor-fork columns the manifest does not know at all
    if not tstate.get("unknown_shadow_done"):
        stmts = unknown_column_shadow_statements(
            table, base_entry, src, arch, src_info[table])
        for sql in stmts:
            query(sql)
        if stmts:
            counts["unknown_column_shadows"] += 1
            report("{0}: unmapped column(s) {1} shadow-captured to "
                   "{2}.{0}__unknown_cols".format(
                       table, ", ".join(unknown_columns(
                           base_entry, src_info[table])), arch))
        tstate["unknown_shadow_done"] = True
        save_progress(state_dir, progress)


def reconcile_seed_rows(ctx, query, plain, src_schema: str,
                        dst_schema: str, state_dir: str, report,
                        progress: Dict,
                        dst_info: Dict[str, Dict[str, dict]],
                        admin_user: str,
                        make_password_hash) -> Optional[str]:
    """Create the break-glass admin, then remove CARLOS's seeded rows.

    Returns the admin's provider_no (already recorded in the ledger on a
    resume). The ordering is why this is its own step: the seed clinician
    is what the admin is cloned from, so it cannot be deleted first, and
    the clinic's rows reuse the seed ids, so it cannot be deleted last.
    """
    from .util import die
    from . import o19roles  # imports this module; resolved lazily
    src, dst = src_schema, dst_schema
    # -- seed reconciliation (strictly ordered, before provider/security) --
    # Resumable in two recorded steps: admin rows inserted, then seeds
    # deleted. A retry after an interrupted insert clears the partial admin
    # first; a retry after the inserts only re-runs the (idempotent)
    # deletes — the seed clinician is still there to clone from until
    # the deletes have run. The admin's identity is bound to the ledger:
    # a different --admin-user on resume is refused, never silently
    # swapped (the retry deletes would drop the first admin's login).
    recorded_user = progress.get("admin_user")
    if recorded_user and recorded_user != admin_user:
        die("this import created break-glass admin '{0}'; --admin-user "
            "'{1}' differs. Resume with the recorded name.".format(
                recorded_user, admin_user))
    admin_pn = progress.get("admin_provider_no")
    if not progress.get("seed_done"):
        if not progress.get("seed_admin_inserted"):
            if admin_pn:
                for sql in seed_admin_cleanup_statements(dst, admin_user,
                                                         admin_pn):
                    query(sql)
            else:
                max_pn = plain(
                    "SELECT IFNULL(MAX(CAST(provider_no AS SIGNED)), 0) "
                    "FROM `{0}`.provider WHERE provider_no REGEXP "
                    "'^[0-9]+$'".format(src))[0][0]
                admin_pn = str(int(max_pn) + 1)
                if admin_pn == o19map_schema.SEED_PROVIDER_NO:
                    # a clinic whose vendor purged oscardoc leaves 999997
                    # as the high water mark; cloning the seed clinician
                    # onto its own provider_no is a duplicate-key insert
                    # AFTER the credentials file and the ledger mark are
                    # written, and the resume then deletes the rows the
                    # clone reads from
                    admin_pn = str(int(admin_pn) + 1)
                width = dst_info.get("provider", {}).get(
                    "provider_no", {}).get("char_len", 0)
                if width and len(admin_pn) > width:
                    die("cannot allocate a break-glass provider_no: the "
                        "clinic's highest numeric provider_no ({0}) leaves "
                        "no room in provider.provider_no ({1} chars). "
                        "Shorten a provider number in the source, "
                        "re-export, and re-run with --resume --restage; "
                        "nothing has been written to the target."
                        .format(max_pn, width))
            # the admin's security/secUserRole rows take auto ids — bump
            # the counters above the clinic's id range or the later
            # id-preserving copy collides with the admin's rows (found
            # live in rehearsal)
            for table, pk in (("security", "security_no"),
                              ("secUserRole", "id")):
                src_max = int(plain(
                    "SELECT IFNULL(MAX(`{0}`), 0) FROM `{1}`.`{2}`".format(
                        pk, src, table))[0][0])
                query("ALTER TABLE `{0}`.`{1}` AUTO_INCREMENT = {2}".format(
                    dst, table, src_max + 1000))
            password, pw_hash, pin = make_password_hash()
            cred_path = os.path.join(state_dir, "admin-credentials.txt")
            if os.path.exists(cred_path) and not progress.get(
                    "admin_provider_no"):
                # a previous import's break-glass password (cleanup keeps
                # the file on purpose): set aside, never overwritten
                stamp = time.strftime("%Y%m%dT%H%M%S")
                n = 0
                while True:
                    aside = "{0}.previous-{1}{2}".format(
                        cred_path, stamp, "-{0}".format(n) if n else "")
                    try:
                        # O_EXCL: a second import in the same second must
                        # not overwrite the first one's set-aside file
                        os.close(os.open(aside, os.O_WRONLY | os.O_CREAT
                                         | os.O_EXCL, 0o600))
                    except FileExistsError:
                        n += 1
                        continue
                    os.replace(cred_path, aside)
                    break
            # file-first, before any SQL touches accounts (bootstrap-admin's
            # contract: never leave a credential that exists only in memory)
            fd = os.open(cred_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                         0o600)
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("break-glass administrator (created by import-o19)\n"
                         "user: {0}\nprovider_no: {1}\npassword: {2}\n"
                         "pin: {3}\nforced password reset on first login\n"
                         .format(admin_user, admin_pn, password, pin))
            os.chmod(cred_path, 0o600)
            progress["admin_provider_no"] = admin_pn
            progress["admin_user"] = admin_user
            save_progress(state_dir, progress)
            for sql in seed_admin_statements(dst, admin_user, admin_pn,
                                             pw_hash, pin):
                query(sql)
            progress["seed_admin_inserted"] = True
            save_progress(state_dir, progress)
            report("break-glass admin '{0}' (provider {1}) created; "
                   "credentials in {2}".format(admin_user, admin_pn,
                                               cred_path))
        for sql in seed_delete_statements(dst):
            query(sql)
        # rows the webapp created on its first start (a packaged host has
        # booted before the import): the clinic's rows reuse their ids
        for sql in o19roles.startup_row_delete_statements(dst):
            query(sql)
        progress["seed_done"] = True
        save_progress(state_dir, progress)
        report("seeded clinician and startup-created rows removed")
    return admin_pn


def etl_unknown_tables(run: 'EtlRun') -> None:
    """Preserve every staged table the manifest has never heard of.

    A vendor fork's own tables land here. The unknown-as-archive sign-off
    the operator gave is a preservation promise, not permission to drop,
    so each is copied to o19_archive AND given a live import_archived_
    twin -- except an empty one, which is named in the report rather than
    silently skipped.
    """
    query, plain = run.query, run.plain
    src, dst, arch = run.src, run.dst, run.arch
    state_dir, progress = run.state_dir, run.progress
    src_info, counts = run.src_info, run.counts
    unknown_lines = run.kept.setdefault("unknown", [])
    # -- tables the manifest does not know: archived whole ------------------
    # (the unknown-as-archive sign-off is a preservation promise, not a
    # permission to drop)
    unknown_tables = sorted(t for t in src_info
                            if t not in o19map_schema.TABLES)
    for table in unknown_tables:
        tstate = progress["tables"].setdefault(table, {})
        if tstate.get("done"):
            if not tstate.get("empty"):
                counts["unknown_archived"] += 1
            continue
        n = int(plain("SELECT COUNT(*) FROM `{0}`.{1}".format(
            src, ident(table)))[0][0])
        if n == 0:
            unknown_lines.append("{0}: empty, not archived".format(table))
            tstate["empty"] = True
        else:
            for sql in preserve_statements(table, src, arch, dst):
                query(sql)
            unknown_lines.append(
                "{0}: {1} row(s) preserved at {2}.{0} and {3}.{4}".format(
                    table, n, arch, dst, archived_table(table)))
            counts["unknown_archived"] += 1
        tstate["done"] = True
        save_progress(state_dir, progress)


def report_etl_findings(run: 'EtlRun') -> None:
    """Render the per-class findings the table pass accumulated.

    Every list here is read from the ledger-backed ``kept`` dict, so a
    resumed run reports what the crashed run found as well as its own --
    the ledger's marks make the second pass skip the work, which means it
    could not re-derive these lines.
    """
    report, src_info = run.report, run.src_info
    unknown_lines = run.kept.setdefault("unknown", [])
    drop_lines, reference_lines = run.drop_lines, run.reference_lines
    archived_col_lines = run.archived_col_lines
    shadow_notes, merge_lines = run.shadow_notes, run.merge_lines
    idmap_lines, fk_lines = run.idmap_lines, run.fk_lines
    if unknown_lines:
        report("unknown (unclassified) tables:\n  "
               + "\n  ".join(unknown_lines))
    if run.kept.get("form_answers"):
        report("saved answers that belong to no form of the copy. CARLOS does "
               "not show them, and every column of them is preserved:\n  "
               + "\n  ".join(run.kept["form_answers"]))
    if drop_lines:
        report("removed-module tables: no CARLOS home, nothing orphaned "
               "either — their rows are preserved, not deleted:\n  "
               + "\n  ".join(drop_lines))
    if reference_lines:
        report("reference tables where CARLOS's own data wins; the "
               "clinic's rows are preserved for comparison:\n  "
               + "\n  ".join(reference_lines))
    if archived_col_lines:
        report("columns CARLOS has no home for, preserved on the live "
               "table (source type and value kept verbatim):\n  "
               + "\n  ".join(archived_col_lines))
    twin_exempt_lines = run.twin_exempt_lines
    if twin_exempt_lines:
        report("columns preserved in o19_archive ONLY. The live table "
               "cannot take another column -- MySQL's table-definition "
               "ceiling -- so these have no `import_archived_` twin "
               "beside the row. Each line names the archive table its "
               "values are in: `<table>__dropped` for the columns "
               "CARLOS has no home for, `<table>__unknown_cols` for the "
               "ones a clinic's own fork added. Both capture every row "
               "whose value is not the column default, with the row's "
               "identifying columns beside it, and the archive CSV "
               "export is made from them; a row where all of them held "
               "the default carries nothing to preserve:\n  "
               + "\n  ".join(twin_exempt_lines))
    if shadow_notes:
        report("dropped-column capture:\n  " + "\n  ".join(shadow_notes))
    if merge_lines:
        report("clinic rows the CARLOS seed overrode on a merge table "
               "(the live table holds CARLOS's row; the clinic's is "
               "preserved, not discarded):\n  " + "\n  ".join(merge_lines))
    differing_path = write_merge_differences(run.state_dir,
                                             run.differing_keys)
    if run.differing_lines:
        report("clinic rows that differ from the CARLOS row on their key "
               "-- edits to a stock row, as opposed to untouched stock "
               "rows; review {0} and re-apply what the clinic keeps after "
               "go-live:\n  ".format(differing_path or MERGE_DIFFERENCES_FILE)
               + "\n  ".join(sorted(run.differing_lines)))
    if idmap_lines:
        report("surrogate ids reassigned on merge (child foreign keys "
               "remapped through the id maps):\n  "
               + "\n  ".join(idmap_lines))
    if fk_lines:
        report("dangling foreign keys in the source:\n  "
               + "\n  ".join(fk_lines))
    if run.consent_lines:
        report("consent records: each patient holds one live record "
               "per consent type (no row is dropped; a retired row "
               "keeps its values except `deleted`, and a flag the dump "
               "left NULL is filled):\n  "
               + "\n  ".join(run.consent_lines))
    token_tables = [t for t in getattr(o19map_schema, "CREDENTIAL_TABLES",
                                       ()) if t in src_info]
    if token_tables:
        report("API credentials and access tokens preserved (sign-off carry-credentials "
               "recorded when rows were present) — verify integrations before "
               "go-live (tokens issued by the OSCAR 19 install keep "
               "working): " + ", ".join(token_tables))


def fitted_entries(src_info, dst_info, protect_residuals: bool = True):
    """What the copy does with every mapped table of this dump: the manifest's entries fitted
    to the columns that the dump has, with the report's lines about each difference."""
    src_tables = set(src_info)
    effective: Dict[str, dict] = {}
    patch_notes: List[str] = []
    adaptive_lines: List[str] = []
    drift_lines: List[str] = []
    for table, entry in o19map_schema.TABLES.items():
        if entry["class"] in ("copy", "merge") and table in src_info:
            adjusted, notes = effective_entry(table, entry,
                                              src_info[table], src_tables, protect_residuals)
            effective[table] = o19forms.with_parents(table, adjusted, src_info)
            patch_notes.extend(notes)
            adaptive_lines.extend(adaptive_report_lines(table, entry, src_info[table]))
            drift_lines.extend(adaptive_drift_lines(table, adjusted,
                                                    dst_info.get(table) or {}))
    return effective, patch_notes, adaptive_lines, drift_lines


def reader(query, schema: str, staged: Dict[str, str]):
    """`query` for a dry run. It sends SELECT statements only, so nothing is written, not even
    a temporary table. It finds a staged table under the name that the dump gave it: P4 renames
    such a table to the manifest's spelling, and a dry run does not."""
    name = re.compile(r"(`{0}`\.)(`?)([A-Za-z0-9_$]+)\2".format(re.escape(schema)))

    def read(sql):
        if not sql.lstrip().upper().startswith("SELECT "):
            raise RuntimeError("a dry run only reads, and this check would write")
        return query(name.sub(lambda m: m[1] + ident(staged.get(m[3], m[3])), sql))
    return read


def copy_refusals(ctx) -> List[str]:
    """What P4 would refuse before its first write, for a dry run.

    A real import asks this itself, but only after the services are stopped and the
    snapshot is taken: on the day of the change-over. ctx["accepted"] holds every sign-off
    that the operator has given or can still give."""
    from .util import log
    src, dst, arch = ctx["src_schema"], ctx["target_db"], ctx["archive_schema"]
    src_info = introspect_columns(ctx["query"], src)
    if unsafe_identifiers(src_info):
        return []  # the preflight names them, and no statement may carry such a name
    spelling = {table.lower(): table for table in o19map_schema.TABLES}
    staged = {spelling[live.lower()]: live for live in src_info
              if live.lower() in spelling and spelling[live.lower()] not in src_info}
    for table, live in staged.items():
        src_info[table] = src_info.pop(live)
    plain, query = (reader(ctx[name], src, staged) for name in ("query", "query_etl"))
    dst_info = introspect_columns(plain, dst)
    effective = fitted_entries(src_info, dst_info)[0]
    log("checks before the copy: text encoding")
    # the preflight asks for the two sign-offs about text encoding itself
    repairs = detect_repairs(plain, src, {"charset-repair", o19_preflight.KEEP_UNREPAIRABLE_TEXT})
    return etl_precheck_problems(ctx, plain, query, src, arch, src_info, dst_info, effective, repairs,
                                 ctx.get("admin_user"), preflighted=True)


def consent_review_count(ctx) -> int:
    """How many consent records P4 will certainly store differently, and so asks a person to review:
    those with an empty flag, and surplus live ones of one patient and type. More can come when
    two consent types of the dump become one."""
    src = ctx["src_schema"]
    names = [t for t in schema_tables(ctx["query"], src) if t.lower() == CONSENT_TABLE.lower()]
    if len(names) != 1:
        return 0
    query = reader(ctx["query"], src, {CONSENT_TABLE: names[0]})
    columns = introspect_columns(ctx["query"], src)[names[0]]
    empty, live = consent_null_flag(columns), consent_source_live(columns)
    pair = [consent_source_col(columns, c) for c in ("demographic_no", "consent_type_id")]
    table = "`{0}`.`{1}` s".format(src, CONSENT_TABLE)
    total = int(query("SELECT COUNT(*) FROM {0} WHERE {1}".format(table, empty))[0][0])
    if all(pair):
        # one of each pair stays live; those with an empty flag are counted above
        total += int(query(
            "SELECT IFNULL(SUM(n - 1), 0) FROM (SELECT COUNT(*) AS n FROM {0} WHERE {1} AND NOT ({4}) "
            "AND {2} IS NOT NULL AND {3} IS NOT NULL GROUP BY {2}, {3}) k"
            .format(table, live, pair[0], pair[1], empty))[0][0])
    return total


def run_etl(ctx, make_password_hash: Callable[[], Tuple[str, str, str]]):
    """Execute P4. make_password_hash() -> (password, bcrypt_hash, pin)
    so the crypto (and its bcrypt dependency) stays injectable."""
    from .util import die
    from . import o19roles  # imports this module; resolved lazily
    query = ctx["query_etl"]          # carries the session prelude
    plain = ctx["query"]
    src, dst, arch = ctx["src_schema"], ctx["target_db"], ctx["archive_schema"]
    state_dir = ctx["state_dir"]
    report = ctx["report"]

    src_info = introspect_columns(plain, src)
    # the first thing decided about the staged dump, before the staging
    # schema is touched: a table or column name outside the identifier
    # class is refused outright (root runs every statement below)
    odd = unsafe_identifiers(src_info)
    if odd:
        die("ETL pre-checks failed ({0}): the staged dump "
            .format(precheck_scope(state_dir))
            + "carries {0} table/column name(s) outside the accepted "
              "identifier class [A-Za-z0-9_$] — not an OSCAR 19 clinic "
              "dump as shipped; rename them in the source and re-export: "
              "{1}".format(len(odd),
                           ", ".join(repr(x) for x in odd[:10])))
    renamed = normalize_table_case(plain, src, list(src_info), state_dir)
    if renamed:
        report("staged table names normalised to the manifest spelling "
               "(source server ran lower_case_table_names=1):\n  "
               + "\n  ".join(renamed))
        src_info = introspect_columns(plain, src)
    dst_info = introspect_columns(plain, dst)
    progress = load_progress(state_dir, ctx.get("dump_sha256"),
                             o19map_schema.SCHEMA_MAP_VERSION, ETL_CONTRACT_VERSION)
    # Run and verify a partial copy with its original repair policy.
    protect_residuals = progress.setdefault(
        PROTECT_CHARSET_RESIDUALS, not (progress["tables"] or progress.get("admin_provider_no")))

    effective, patch_notes, adaptive_lines, drift_lines = fitted_entries(src_info, dst_info, protect_residuals)
    if patch_notes:
        report("patch-level variance ({0} note(s)):\n  ".format(
            len(patch_notes)) + "\n  ".join(patch_notes))
    if adaptive_lines:
        # the columns of another OSCAR line that CARLOS has by name: what
        # the copy is to fill from them and what it is to archive instead,
        # and why (P2 wrote the same decisions to adaptation-ledger.txt).
        # Written before the prechecks and the copy, so it is the plan:
        # a refusal below leaves it standing as what was planned, and the
        # copy's own parity checks say what was written.
        filled = sum(len(e.get(o19debug.ADAPTIVE_ENTRY_KEY) or {})
                     for e in effective.values())
        report("adaptive columns planned: {0} to be filled from the dump, "
               "{1} to be archived instead:\n  ".format(
                   filled, len(adaptive_lines) - filled)
               + "\n  ".join(adaptive_lines))
    if drift_lines:
        # differences that change no value; one that would is refused
        # among the pre-checks below (adaptive_target_refusals)
        report("adaptive columns this target declares otherwise than the "
               "manifest ({0}):\n  ".format(len(drift_lines))
               + "\n  ".join(drift_lines))

    # the charset scan first (reads only): the never-truncate pre-check
    # below must measure the text as it will be stored, i.e. repaired
    scan_notes: List[str] = []
    charset_audit: dict = {}
    unrepairable_text: Dict[str, int] = {}
    repairs = detect_repairs(plain, src, ctx["accepted"], scan_notes, charset_audit,
                             unrepairable_text, protect_residuals)
    if scan_notes:
        report("charset scan:\n  " + "\n  ".join(scan_notes))
    if repairs:
        report("per-row charset repair active on: " + ", ".join(
            sorted("{0}.{1}".format(t, c)
                   for t, cs in repairs.items() for c in cs)))

    # -- loud pre-checks over every table before the first write ----------
    admin_user = validate_admin_user(ctx["admin_user"])
    problems = etl_precheck_problems(
        ctx, plain, query, src, arch, src_info, dst_info, effective,
        repairs, admin_user)
    if o19map_schema.clinical_defaults_supported():
        access_problems, access_changes = clinical_default_findings(ctx, plain, src, src_info)
        problems.extend(access_problems)
        if access_changes:
            report("Access changes with Programs and facility filtering off, and provider consent retired:\n  "
                   + "\n  ".join(access_changes))
            if ACCESS_CHANGES_ACCEPT not in ctx["accepted"]:
                problems.append("review the reported access changes and repeat with --accept "
                                + ACCESS_CHANGES_ACCEPT)
            else:
                report("Operator acknowledged the reported access changes.")
        report("Target patient program index: 0 (CARLOS). The copy preserves historical program references.")
    if problems:
        die("ETL pre-checks failed ({0}):\n  ".format(
            precheck_scope(state_dir)) + "\n  ".join(problems))

    # enum values outside the target set fall to the column default —
    # counted up front so the fallback is never silent
    enum_lines = enum_fallback_lines(query, src, arch, dst_info,
                                     effective, repairs)
    if enum_lines:
        report("enum fallbacks:\n  " + "\n  ".join(enum_lines))

    # the same rule for the other substitution the server makes on our
    # behalf: OSCAR 19 left nullable what CARLOS requires, and a NULL
    # becomes the type's zero (or, for a NOT NULL timestamp, the moment
    # of the import). Counted here so a changed value reaches the
    # operator's report rather than only the database.
    null_lines = not_null_coercion_lines(query, src, arch, dst_info,
                                         effective, repairs)
    if null_lines:
        report("values CARLOS requires, supplied by the server:\n  "
               + "\n  ".join(null_lines))
    supplied_lines = primitive_supplied_lines(dst_info, effective)
    if supplied_lines:
        report("columns CARLOS added after the fork, supplied by the "
               "import:\n  " + "\n  ".join(supplied_lines))

    # the target's own charset and collation (see schema_collation): the
    # id maps, snapshots and pruned tables built here are compared with
    # live CARLOS columns, and a server whose utf8mb4 default differs
    # from CARLOS's declared utf8mb4_general_ci refuses that comparison
    for statement in archive_schema_statements(
            arch, schema_collation(plain, dst)):
        plain(statement)
    # The repair set goes in the ledger because P7's value-level check
    # rebuilds the copy's own expressions and must use the set THAT RAN.
    # Re-deriving it there would be a second scan that could disagree,
    # and a verification modelling the copy differently from the copy
    # proves nothing. Recorded on every pass, so a resume that finds new
    # mojibake (a restage) does not verify against the old set.
    progress["repairs"] = dict((t, sorted(cs)) for t, cs in repairs.items())
    progress["charset_rules"] = charset_audit
    progress["unrepairable_text"] = unrepairable_text
    save_progress(state_dir, progress)
    billing_sources = {table: table for table in o19billing.TABLES
                       if o19billing.mapped(table, effective.get(table, {}))}
    prior_billing = progress.get("tables", {})
    legacy_billing = any(prior_billing.get(table, {}).get("billing_started")
                         and not prior_billing[table].get(o19billing.GENERATION_FILES)
                         for table in billing_sources)
    billing_plan = (o19billing.plan_generations(ctx, src, billing_sources, dst_info,
                                               o19billing.recorded_latest_policy(progress))
                    if billing_sources and not legacy_billing else None)

    # Has the target been rewound under this ledger? The pre-import
    # restic snapshot covers the workspace as well as the CARLOS schema
    # and the documents tree, but an operator can restore the database
    # alone (a `carlos-ctl backup` DB restore covers only the CARLOS
    # schema) and end up with a pristine database and a ledger that
    # still says two hundred tables are done. A --resume then skips
    # every one of them, leaving CARLOS seed rows in the clinic's place.
    # The break-glass admin is the cheapest witness: this run created
    # it, so its absence means the target is not the one this ledger
    # describes. The other half of the rollback -- BOTH restored, so
    # state.json is rewound past an ETL ledger that survives -- is
    # caught before P1 by o19import.rewound_workspace_refusal, because
    # this witness sits behind a gate that inconsistency blocks.
    # ...but only once the INSERT is recorded. Between the ledger save
    # that names the provider_no and the seed INSERT itself there is a
    # window in which the row legitimately does not exist yet; the
    # partial-admin retry below (seed_admin_cleanup_statements) is what
    # covers that, and this witness would otherwise refuse the resume it
    # is meant to protect.
    recorded_pn = progress.get("admin_provider_no")
    if recorded_pn and progress.get("seed_admin_inserted"):
        # QUOTED, like every sibling builder (seed_admin_statements,
        # seed_admin_cleanup_statements, admin_row_count_sql). Unquoted,
        # MySQL resolves `varchar_col = <number>` by coercing the COLUMN,
        # so `provider_no = 104` matches '104-A' -- measured on 10.11 --
        # and this witness would accept an unrelated provider row as
        # proof that the break-glass administrator is still there. It
        # also made `_sql_str` inert in the one slot where the value is
        # read back from the ledger rather than validated.
        still_there = int(plain(
            "SELECT COUNT(*) FROM `{0}`.provider WHERE provider_no = '{1}'"
            .format(dst, _sql_str(recorded_pn)))[0][0])
        if not still_there:
            die("the target no longer holds this import's break-glass "
                "administrator (provider_no {0}), but the ledger records "
                "its work — the database was rewound underneath it "
                "(a restored snapshot does not cover {1}). This run "
                "cannot be resumed: move {1} aside and start the import "
                "over against the restored database."
                .format(recorded_pn, state_dir))

    # -- seed reconciliation (strictly ordered, before provider/security) --
    admin_pn = reconcile_seed_rows(ctx, query, plain, src, dst, state_dir,
                                   report, progress, dst_info, admin_user,
                                   make_password_hash)
    seed_group = set(seed_group_tables())

    # -- CARLOS seed snapshot (before any clinic row lands) -----------------
    # the pristine target IS the seed; the roles post-step reads the
    # snapshot for the privilege diff, the role append and the template
    # choice, and it must predate the merges below
    if not progress.get("seed_priv_snapshot"):
        for sql in o19roles.snapshot_statements(dst, arch):
            query(sql)
        progress["seed_priv_snapshot"] = True
        save_progress(state_dir, progress)

    # -- table loop --------------------------------------------------------
    counts = {"copy": 0, "merge": 0, "archive": 0, "drop": 0,
              "reference": 0, "rows": 0, "unknown_archived": 0,
              "unknown_column_shadows": 0, "merge_overridden": 0}
    # per-table findings are persisted in the ledger as they are made, so
    # a resumed run's report still carries the lines of tables the crashed
    # run completed (they are never re-derived: the marks skip the work)
    kept = progress.setdefault("report_lines", {})
    absent_tables: List[str] = []
    # tables whose target rows P0 tolerated because this copy deletes them
    tolerated_tables = set(getattr(
        o19map_schema, "PRISTINE_TOLERATED_TABLES", ()))
    run = EtlRun(ctx, progress, src_info, dst_info, effective, repairs,
                 admin_user, admin_pn, seed_group, tolerated_tables,
                 counts, kept, absent_tables)
    for table in etl_order(o19map_schema.TABLES):
        entry = o19map_schema.TABLES[table]
        cls = entry["class"]
        if table not in src_info:
            etl_absent_table(run, table, cls)
            continue
        entry = effective.get(table, entry)
        tstate = progress["tables"].setdefault(table, {})
        if cls == "reference":
            etl_reference_table(run, table, tstate)
            continue
        if cls == "drop":
            etl_drop_table(run, table, tstate)
            continue
        if cls == "archive":
            etl_archive_table(run, table, tstate)
            continue

        dcols = dst_info[table]
        repaired = repairs.get(table)
        mapped = dict(entry, cols=[c for c in entry.get("cols", []) if c in entry.get("fk_remap", {})])
        widths = width_problems(query, table, mapped, src, dcols, src_info[table], repaired, arch,
                                diagnostics=ctx.get("diagnostics"), target_schema=dst)
        if widths:
            raise QueryError("\n".join(widths))
        for col, sql in numeric_capacity_precheck_sql(
                table, mapped, src, dcols, src_info[table], repaired, arch):
            n = int(query(sql)[0][0])
            if n:
                raise QueryError("{0}.{1}: {2} mapped value(s) exceed the target numeric range, scale or precision; no table copy checkpoint recorded".format(table, col, n))
        # the shadow captures in etl_post_copy describe the manifest's own
        # view of this table, so they read the entry BEFORE the archived
        # columns are folded in -- otherwise a vendor-fork column stops
        # being "unknown" the moment it is preserved, and the o19_archive
        # verification copy the operator was promised disappears
        base_entry = entry
        entry = etl_archived_columns(run, table, entry, tstate, dcols)
        if cls == "merge":
            etl_merge_table(run, table, entry, tstate, dcols, repaired)
        else:
            if table in o19billing.TABLES:
                o19billing.prepare(run, table, entry, tstate, dcols, billing_plan)
                if billing_plan is not None:
                    entry = dict(entry, **{o19billing.GENERATION_FILES: True})
            ranked = table == CONSENT_TABLE and consent_live_ranked(entry)
            if ranked:
                etl_consent_live(run, entry, tstate, dcols)
            etl_copy_table(run, table, entry, tstate, dcols, repaired)
            if ranked:
                etl_consent_check(run)
        etl_post_copy(run, table, entry, base_entry, tstate, dcols)
    # persisted for the validation report, which is written by a later
    # phase and cannot re-derive them: the ledger's marks make the second
    # pass skip the work that produced them
    kept["absent"] = list(absent_tables)
    save_progress(state_dir, progress)
    if absent_tables:
        report("manifest tables absent from this dump ({0}; patch-level "
               "variance — nothing copied for them):\n  ".format(
                   len(absent_tables)) + "\n  ".join(absent_tables))

    etl_unknown_tables(run)
    # The source-only tables have been fully captured. Project active visits only.
    from . import o19editions, o19split
    for projection in (o19editions, o19split):
        projection.copy(query, src, dst, src_info, dst_info)
    report_etl_findings(run)

    # -- roles, privileges and CARLOS-required rows (M8) -------------------
    o19roles.run_roles(ctx, progress,
                       lambda: save_progress(state_dir, progress))

    query(force_reset_statement(dst))
    report("forcePasswordReset set for every imported user")
    report("ETL complete: {0} copied, {1} merged, {2} archived, "
           "{3} reference (CARLOS wins, clinic rows kept in {6}), "
           "{4} removed-module table(s) preserved, {5} unknown table(s) "
           "preserved. Preserved tables live at {6}.<table> and "
           "{7}.{8}<table>".format(
               counts["copy"], counts["merge"], counts["archive"],
               counts["reference"], counts["drop"],
               counts["unknown_archived"], arch, dst, ARCHIVED_PREFIX))
    return counts


# --------------------------------------------------------------------------
# P7 core — row parity
# --------------------------------------------------------------------------

ADMIN_ROW_PREDICATES = {
    # the only tables that legitimately gain rows beyond the copy: the
    # break-glass admin's own identity (seeds were removed before the copy)
    "provider": "provider_no = '{pn}'",
    "security": "user_name = '{user}' AND provider_no = '{pn}'",
    "secUserRole": "provider_no = '{pn}'",
}


#: how many rows the roles step may synthesise per table where the number
#: is fixed by construction (one OSCAR program, one Rich Text Letter seed);
#: the other appended tables scale with the clinic's provider count
APPENDED_ROW_MAX = {"program": 1, "eform": 1}


def admin_row_count_sql(table: str, dst_schema: str, admin_user: str,
                        admin_provider_no: str) -> Optional[str]:
    """Counts the break-glass administrator's own rows in `table`, or None
    when that table has no such row.

    P7 parity subtracts these: the admin is created by this import and
    has no staging twin, so its rows are an expected delta rather than a
    mismatch."""
    predicate = ADMIN_ROW_PREDICATES.get(table)
    if not predicate:
        return None
    return "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE {2}".format(
        dst_schema, table, predicate.format(
            user=_sql_str(admin_user), pn=_sql_str(admin_provider_no)))


# Tables a post-step legitimately appends to beyond the copy: the roles
# step (CARLOS-only roles, the OSCAR program, synthesised memberships and
# facility links) and the phone conversion. Target rows with no staging
# twin on these keys are the tolerated delta — and only as many as that
# step's ledger recorded. A table here with no recorded count is held to
# the plain row count, exactly as before.
APPENDED_ROW_KEYS = {
    "secRole": ["role_name"],
    "program": ["name"],
    "program_provider": ["program_id", "provider_no", "role_id"],
    "provider_facility": ["provider_no", "facility_id"],
    # the Rich Text Letter v1 seed adds one row with a fresh fid
    "eform": ["fid"],
    # the phone conversion's phone_preference and phoneComment rows. By
    # id, not (demographic_no, key_val): the table keeps older rows of a
    # key, so a natural key can find a "twin" for a row the step added,
    # while a fresh AUTO_INCREMENT id never has one in an id-intact copy.
    # P7 checks this count against the committed conversion report.
    "demographicExt": ["id"],
}

#: staging tables the roles post-step reads or appends to; refused by the
#: ETL pre-checks when absent from the dump
# generated from the overlay and shared with the standalone preflight,
# so the assessment refuses the same dump this pre-check does.
# Snapshotting at IMPORT time is safe only because REQUIRED_TABLES is
# province-neutral -- it is one curated overlay list, not part of
# generate_manifests.PROFILE_NAMES -- so o19map_schema.bind() never
# changes it. Read a per-province name through the module instead.
ROLES_STEP_TABLES = tuple(o19map_schema.REQUIRED_TABLES)


def appended_twinless_predicate(table: str, src_schema: Optional[str],
                                dst_cols=None) -> Optional[str]:
    """TRUE for a target row `d` of `table` with no staging twin on the
    keys the table's post-step appends by, or None for a table no
    post-step appends to. An optional table absent from the dump
    (`src_schema=None`) has no source rows to pair with."""
    keys = APPENDED_ROW_KEYS.get(table)
    if not keys:
        return None
    if src_schema is None:
        return "TRUE"
    join = " AND ".join("d.`{0}` <=> {1}".format(k, target_key_expr("s.`{0}`".format(k), (dst_cols or {}).get(k, {}))) for k in keys)
    return "NOT EXISTS (SELECT 1 FROM `{0}`.`{1}` s WHERE {2})".format(
        src_schema, table, join)


def appended_row_count_sql(table: str, src_schema: Optional[str],
                           dst_schema: str, dst_cols=None,
                           unless: Optional[str] = None) -> Optional[str]:
    """Counts target rows in `table` with no staging twin on the keys a
    post-step legitimately appends by, or None for a table no post-step
    appends to.

    Parity tolerates this delta, but only up to what the step's ledger
    recorded -- an unbounded tolerance would absorb a duplicate.

    `unless` (a predicate on `d`) leaves out the twinless rows it holds
    for: with it the count is of the rows the step may NOT have added."""
    twinless = appended_twinless_predicate(table, src_schema, dst_cols)
    if twinless is None:
        return None
    where = twinless + (" AND NOT ({0})".format(unless) if unless else "")
    return "SELECT COUNT(*) FROM `{0}`.`{1}` d WHERE {2}".format(
        dst_schema, table, where)


def schema_tables(plain_query, schema: str) -> set:
    """The BASE TABLE names `schema` currently holds.

    `TABLE_TYPE = 'BASE TABLE'` is not decoration: a mysqldump of a
    clinic database carries its VIEWs too, and information_schema lists
    a view here exactly like a table. Everything this set feeds then
    treats it as one -- and `CREATE TABLE ... LIKE <view>` is error 1347,
    raised in the middle of P4 with the copy already part-written. The
    clinic-side assessment has always filtered (`base_table_names` in
    o19_preflight.py); this is the half that did not, so the two halves
    disagreed about what the dump contains."""
    return {r[0] for r in plain_query(
        "SELECT TABLE_NAME FROM information_schema.TABLES WHERE "
        "TABLE_SCHEMA = '{0}' AND TABLE_TYPE = 'BASE TABLE'"
        .format(schema))}


#: A character set or collation name as information_schema reports it.
#: Both go back into DDL unquoted, so anything else is refused rather
#: than interpolated.
_CHARSET_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


def schema_collation(plain_query, schema: str
                     ) -> Optional[Tuple[str, str]]:
    """The (character set, collation) `schema` was created with, or None
    when information_schema does not describe it.

    The target's pair is what every table the import builds for itself
    must carry. A `CHARSET=utf8mb4` clause with no COLLATE takes the
    SERVER's default collation for utf8mb4, and on MariaDB 11.8 (Ubuntu
    26.04) `character_set_collations` remaps that to utf8mb4_uca1400_ai_ci
    even where collation-server says utf8mb4_general_ci -- so a table
    declared that way compares with a CARLOS column (declared
    utf8mb4_general_ci) as an "Illegal mix of collations", ERROR 1267.
    Measured on the first 26.04 rehearsal: the roles step's backfill of
    `encounterForm__pruned` against `carlos.encounterForm`."""
    rows = plain_query(
        "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME "
        "FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = '{0}'"
        .format(_sql_str(schema)))
    if not rows or len(rows[0]) < 2:
        return None
    charset, collation = str(rows[0][0] or ""), str(rows[0][1] or "")
    if not (_CHARSET_NAME_RE.match(charset)
            and _CHARSET_NAME_RE.match(collation)):
        return None
    return charset, collation


def archive_schema_statements(archive_schema: str,
                              collation: Optional[Tuple[str, str]]
                              ) -> List[str]:
    """Create the archive schema with the TARGET's character set and
    collation, and bring an archive that already exists (a resumed
    workspace, or one an earlier carlos-ctl created bare) to the same.

    Every table the import creates in the archive without a charset of
    its own -- id maps, pre-merge snapshots, the pruned encounter forms
    -- inherits this default, and those are exactly the tables later
    compared with live CARLOS columns. `ALTER DATABASE` changes only the
    default for tables created afterwards; the tables the archive already
    holds keep theirs, which is what the `CREATE TABLE ... LIKE` copies
    of latin1 staging tables need. Without a target pair (information_
    schema silent) the schema is created bare, as before."""
    if not collation:
        return ["CREATE DATABASE IF NOT EXISTS `{0}`".format(archive_schema)]
    clause = " DEFAULT CHARACTER SET {0} COLLATE {1}".format(*collation)
    return ["CREATE DATABASE IF NOT EXISTS `{0}`{1}".format(
                archive_schema, clause),
            "ALTER DATABASE `{0}`{1}".format(archive_schema, clause)]


#: Manifest classes whose rows CARLOS itself never stores, and so are
#: only ever reachable through a preserved copy. `reference` is here too:
#: the live table exists but holds CARLOS's own rows, so the clinic's are
#: preserved in `o19_archive` alone (no live twin would be meaningful --
#: the name is taken).
PRESERVED_CLASSES = ("archive", "drop", "reference")

#: Every class the ETL knows how to run. The dispatch in `run_etl` ends
#: in `else: copy`, and both halves of P7's parity SKIP a class they do
#: not recognise -- so a class added to the manifest without a matching
#: branch would be COPIED into the live schema and verified by nothing.
#: `unknown_manifest_classes` refuses before the first write instead.
KNOWN_CLASSES = ("copy", "merge", "archive", "drop", "reference")
#: preserved into `o19_archive` only, with NO `import_archived_` twin:
#: the live table already exists and holds CARLOS's own rows, so a twin
#: beside it would be a second copy of a table that is not missing.
#: `merge` is here because a clinic row whose natural key collides with a
#: CARLOS seed row is never inserted -- the seed wins by policy -- and
#: its other columns would otherwise exist nowhere once staging is
#: dropped.
ARCHIVE_ONLY_CLASSES = ("reference", "merge")


def primary_key_columns(plain_query, schema: str) -> Dict[str, List[str]]:
    """`{table: [PRIMARY KEY column, ...]}` in key order."""
    out: Dict[str, List[str]] = {}
    for row in plain_query(
            "SELECT TABLE_NAME, COLUMN_NAME FROM information_schema."
            "STATISTICS WHERE TABLE_SCHEMA = '{0}' AND INDEX_NAME = "
            "'PRIMARY' ORDER BY TABLE_NAME, SEQ_IN_INDEX".format(schema)):
        if len(row) >= 2 and row[0]:
            out.setdefault(row[0], []).append(row[1])
    return out


#: Character types, whose comparison a collation decides. Everything
#: else (numbers, dates, blobs, bits) compares exactly under the server's
#: own rules, and must NOT be rendered as text -- a stored DECIMAL(10,4)
#: renders '1.4000' where the same value as an expression over a
#: DECIMAL(10,2) source renders '1.40'.
COLLATED_TYPES = STRING_TYPES + ("set",)

#: Marks a report line that is NOT a verification: a table a value check
#: could not compare, with the reason. It sits in the PASSING list (a
#: table nobody could check is not a failed import), so the wording is
#: the only thing between an operator and reading it as "checked, and
#: fine" -- and `import_report` splits the sections on it. Changing it
#: silently re-files every such line under WHAT ARRIVED.
UNCHECKED_PREFIX = "NOT CHECKED — "

#: Most differing rows named per table in the private details file. It
#: exists so an operator can recognise a pattern, not so it can hold a
#: second copy of the clinic's database.
DETAIL_ROWS = 50


def key_projection(key: Sequence[str], alias: str) -> str:
    """The `select` a value check takes to name rows instead of counting
    them: the target's primary key, from the alias that HAS the row."""
    return ", ".join("{0}.{1}".format(alias, ident(k)) for k in key)


def detail_lines(plain_query, table: str, label: str, sql: str,
                 key: Sequence[str], limit: int = DETAIL_ROWS, *, operation=None) -> List[str]:
    """The keys of the rows one value check disagreed about, for the
    run's PRIVATE details file. `sql` is the same check built with
    `select=key_projection(...)`, so the rows named are exactly the rows
    counted.

    Never the report: a primary key joins straight back to a patient, an
    appointment or a bill, so these lines are PHI-correlating and belong
    in a 0600 file the operator opens deliberately. The report says how
    many, and points at the file.

    A failure here is not a phase failure -- the COUNT already made the
    finding and this only says WHICH rows -- so the reason is recorded
    in place of the keys."""
    try:
        with operation or nullcontext():
            rows = plain_query("{0} LIMIT {1}".format(sql, limit))
    except Exception as exc:                          # noqa: BLE001
        return ["{0} ({1}): keys unavailable ({2})".format(
            table, label, _query_reason(exc))]
    named = ["(" + ", ".join(
        "{0}={1}".format(k, v) for k, v in zip(key, row)) + ")"
        for row in rows]
    return ["{0} ({1}): {2}".format(
        table, label, ", ".join(named) or "no keys returned")]


def value_comparison(col: str, expr: str, dst_info: dict) -> str:
    """`d.<col>` against the expression the copy wrote, compared the way
    a VERIFICATION has to compare.

    For a character column that means converting both sides to utf8mb4
    and comparing binary strings, including trailing spaces. MariaDB's default collation is
    `utf8mb4_general_ci`, and measured on 10.11 it folds BOTH accents and
    case: `'Santé' = 'Sante'` and `'SMITH' = 'smith'` are each 1 under
    it. A plain `<=>` would therefore report a faithful copy for a
    clinic whose patient names had lost their accents -- precisely the
    corruption this check exists to find, and the one a latin1 ->
    utf8mb4 migration is most likely to produce. The CONVERT is what
    makes the two sides comparable at all (staging is latin1, the target
    utf8mb4); the binary comparison makes equality exact after conversion.

    Everything else keeps the plain `<=>`: it is NULL-safe, exact, and
    type-aware, and rendering a number or a date as text to compare it
    would reintroduce the scale mismatch this join exists to avoid.
    """
    target = "d.{0}".format(ident(col))
    dtype = (dst_info.get("type") or "").lower()
    if dtype == "timestamp" and not dst_info.get("nullable"):
        # The one substitution no expression can model: measured on
        # MariaDB 10.11, a NULL into a NOT NULL timestamp stores
        # CURRENT_TIMESTAMP -- the moment of the INSERT, which this
        # check runs minutes later and could never reproduce. Wrapping
        # the WRITE instead would replace the server's stamp with a zero
        # date, i.e. change the data to satisfy the checker. So the
        # source's NULL is accepted here, and counted in the report by
        # `not_null_coercion_lines` rather than passing unmentioned.
        return "({0} IS NULL OR {1} <=> {0})".format(expr, target)
    if dtype not in COLLATED_TYPES:
        return "{0} <=> {1}".format(target, expr)
    # A binary *collation* still has PAD SPACE semantics. Binary strings
    # compare every converted byte, including trailing spaces in VARCHAR/TEXT.
    return ("BINARY CONVERT({0} USING utf8mb4) <=> "
            "BINARY CONVERT({1} USING utf8mb4)"
            .format(target, expr))


def written_expr(entry: dict, col: str, dst_cols: Dict[str, dict],
                 repaired: Optional[set] = None,
                 archive_schema: Optional[str] = None) -> str:
    """The expression the ETL's own INSERT stores in `col`.

    One definition, shared by the copy and merge value checks, because a
    check that models the write differently from the write proves
    nothing. `copy_statement` and `merge_statement` build their SELECT
    lists this way: `source_expr` for the id remaps, renames and curated
    expressions, then `sanitize_expr` for the zero-date NULLIF and the
    enum fallback -- except for an `import_archived_` column, which both
    copy verbatim into a column of the SOURCE's own type and therefore
    must not be sanitized here either."""
    e = source_expr(entry, col, repaired, archive_schema,
                    dst_cols[col]["nullable"])
    # Preserve zero dates as well as SQL NULL in the original form history.
    if entry.get("native_form") == o19forms.RULE or col in (entry.get("archived_cols") or {}):
        return e
    return sanitize_expr(e, dst_cols[col])


#: `post_copy` for one table: (condition, {column: replacement}), where a
#: replacement is an expression or its own (condition, expression) pair
PostCopy = Tuple[str, Dict[str, Union[str, Tuple[str, str]]]]


def post_copy_expr(post_copy: Optional[PostCopy], col: str,
                   original: str) -> str:
    """The value a check expects in `col` once a documented post-copy step
    has run: `original` (what the copy or merge wrote), unless the step's
    condition names this row, in which case its replacement.

    A replacement given as a pair carries its own condition, which decides
    that column alone (the phone conversion: one archive row per column
    value). A bare expression keeps the table's condition (the document
    placeholders: one condition for every column of the row)."""
    if not post_copy or col not in post_copy[1]:
        return original
    condition, replacements = post_copy
    replacement = replacements[col]
    if isinstance(replacement, tuple):
        condition, replacement = replacement
    return "CASE WHEN {0} THEN {1} ELSE {2} END".format(
        condition, replacement, original)


def copy_value_mismatch_sql(table: str, entry: dict, src_schema: str,
                            dst_schema: str, dst_cols: Dict[str, dict],
                            key: Sequence[str],
                            repaired: Optional[set] = None,
                            archive_schema: Optional[str] = None,
                            select: Optional[str] = None,
                            include_missing: bool = False,
                            window: Optional[Tuple[int, int]] = None,
                            post_copy: Optional[PostCopy] = None) -> str:
    """Staging rows whose target twin does NOT hold the value the copy's
    own expression produced (or, for a column `post_copy` names, the
    value its documented post-copy step recorded -- `post_copy_expr`).

    Built from `source_expr` + `sanitize_expr` -- the very expressions
    `copy_statement` selects -- so the check cannot drift from the copy
    it verifies. What it proves is narrow and exact: the ETL applied the
    declared transforms and NOTHING ELSE. Whether each declared transform
    is itself right is a separate claim, proven by value-level tests over
    hand-written cases (the charset repair has its own, in
    verify_sql_semantics.py).

    `<=>` rather than a digest, and this is the reason the copy class
    cannot use one: the expected side is an EXPRESSION and the actual
    side a STORED column, and a stored DECIMAL(10,4) renders '1.4000'
    where the same value as an expression over a DECIMAL(10,2) source
    renders '1.40'. Hashing those disagrees on a faithful copy. `<=>`
    compares VALUES with the server's own type rules and is NULL-safe,
    so it says what the operator actually wants to know.

    `select` replaces the COUNT with a projection (the key columns, for
    the private details file); rows are paired on `key`, which is the
    target's primary key -- an id-intact copy, so the twin of a staging
    row is the target row with the same key.
    """
    def expr(col: str) -> str:
        return post_copy_expr(post_copy, col, written_expr(
            entry, col, dst_cols, repaired, archive_schema))

    # the JOIN uses the server's own equality, because that is what
    # decided which target row IS this staging row's twin; the value
    # comparison is stricter (see value_comparison)
    join = " AND ".join("d.{0} <=> {1}".format(ident(k), target_key_expr(expr(k), dst_cols[k]))
                        for k in key)
    same = " AND ".join(value_comparison(c, expr(c), dst_cols[c])
                        for c in entry["cols"])
    predicate = "NOT ({0})".format(same)
    if include_missing:
        predicate = "(d.{0} IS NULL OR {1})".format(ident(key[0]), predicate)
    if entry.get(o19billing.GENERATION_FILES):
        predicate += " AND " + o19billing.retained_predicate(table, archive_schema)
    copied = o19forms.copied_rows(table, entry, src_schema)
    if copied:
        predicate += " AND " + copied
    predicate += window_filter(entry.get("chunk_by"), window)
    return ("SELECT {0} FROM `{1}`.`{2}` s {6}JOIN `{3}`.`{2}` d ON {4} "
            "WHERE {5}".format(select or "COUNT(*)", src_schema, table, dst_schema,
                                join, predicate, "LEFT " if include_missing else ""))


def copy_multiset_parity(query, table, entry, src, dst, dcols, repaired=None,
                         archive_schema=None, window=None, allow_appended=False):
    """Exact payload/multiplicity proof when rows have no addressable primary key.

    Use the existing independently accumulated SHA lanes with bounded per-field
    hashes. Normalize numeric scale to the target's declared type on both sides;
    text retains every converted byte. SQL collations never decide hash equality.
    """
    failures = []
    for column, sql in temporal_capacity_precheck_sql(
            table, entry, src, dcols, repaired, archive_schema, window):
        count = int(query(sql)[0][0])
        if count:
            failures.append("{0}.{1}: {2} value(s) cannot be represented by the target temporal type".format(table, column, count))
    if failures:
        return failures
    columns = entry["cols"]
    types = {column: dcols[column]["type"] for column in columns}
    expected = {}
    actual = {}
    for column in columns:
        info = dcols[column]
        source = written_expr(entry, column, dcols, repaired, archive_schema)
        stored = "d." + ident(column)
        if info["type"] in NUMERIC_TYPES or info["type"] == "bit":
            source = target_key_expr(source, info)
            stored = target_key_expr(stored, info)
        elif info["type"] in ("date", "datetime", "timestamp", "time"):
            # Keep all source fractional seconds visible to the witness.
            # Both DATE and TIMESTAMP have a lossless DATETIME(6) rendering.
            ctype = "TIME(6)" if info["type"] == "time" else "DATETIME(6)"
            source = "CAST({0} AS {1})".format(source, ctype)
            stored = "CAST({0} AS {1})".format(stored, ctype)
        expected[column], actual[column] = source, stored
    source_where = None
    target_where = None
    if window:
        chunk = ident(entry["chunk_by"])
        source_where = "s.{0} > {1} AND s.{0} <= {2}".format(chunk, *window)
        target_where = "d.{0} > {1} AND d.{0} <= {2}".format(chunk, *window)
    if allow_appended and table in APPENDED_ROW_KEYS:
        keys = APPENDED_ROW_KEYS[table]
        if not all(key in dcols and key in entry["cols"] for key in keys):
            raise ValueError("cannot verify appended rows without the declared natural key")
        join = " AND ".join("d.{0} <=> {1}".format(ident(key), target_key_expr(expected[key], dcols[key])) for key in keys)
        target_where = "EXISTS (SELECT 1 FROM {0}.{1} s WHERE {2})".format(ident(src), ident(table), join)
    digests = []
    for schema, expressions, alias, condition in ((src, expected, "s", source_where), (dst, actual, "d", target_where)):
        rows = query(o19digest.digest_sql(schema, table, columns, types, where=condition,
                                          expressions=expressions, alias=alias))
        digests.append(o19digest.Digest(*map(int, rows[0])))
    return o19digest.compare(table, *digests)


#: Copy- and merge-class tables whose MIGRATED ROWS a declared later
#: step rewrites, with the reason. Their target rows deliberately no
#: longer hold what the ETL wrote, so the value checks cannot make their
#: claim about them -- and would report a mismatch on every clinic if
#: they tried. They are named, not skipped: "we did not check this, and
#: here is why" is a report; silence is not.
#:
#: Tables a later step only INSERTS into or DELETES from are absent on
#: purpose. Staging drives the comparisons, so target-only additions are
#: covered by `row_parity`. Chunked copies explicitly check for missing
#: twins. Historical billing generations have their own retention check.
#:
#: The merge's own `archived_backfill_statement` is not listed either:
#: it writes only `import_archived_` columns, onto rows the merge did
#: not insert, and `merge_content_parity` models that write instead of
#: excusing the table from the check.
POST_ETL_REWRITTEN = {
    "security": "the ETL sets forcePasswordReset on every carried login "
                "(force_reset_statement)",
    "secUserRole": "the roles step activates dormant assignments and "
                   "rewrites role_name to the target's spelling",
    "eform": "the roles step disables eForms of removed modules "
             "(status = 0)",
    "preventions": "the roles step folds legacy prevention_type values "
                   "onto their canonical spelling",
    "HRMDocument": "the documents step repoints reportFile at the report's "
                   "basename inside the CARLOS DOCUMENT_DIR "
                   "(o19docs.hrm_rewrite_sql)",
    "secObjPrivilege": "the roles step rewrites roleUserGroup to the "
                       "target's spelling of the role name",
}


def value_check_entry(table: str, entry: dict,
                      src_info: Dict[str, Dict[str, dict]],
                      dst_info: Dict[str, Dict[str, dict]],
                      src_tables: set,
                      protect_charset_residuals: bool = True) -> Optional[dict]:
    """The manifest entry reduced to what the value checks compare: the
    entry P4 wrote with, over the columns the target has, or None when
    there is no column to compare.

    One definition for the copy check, the merge check and the phone
    conversion's archived-original check, so all three model the same
    write."""
    entry, _notes = effective_entry(table, entry, src_info[table],
                                    src_tables, protect_charset_residuals)
    entry = o19forms.with_parents(table, entry, src_info)
    # the same fold P4 applies before it writes (etl_archived_columns).
    # Without it the `import_archived_` columns are invisible here:
    # the copy check would silently not verify requirement B's column
    # half at all, and the merge check would read the archived
    # BACKFILL -- which writes those columns onto seed rows AFTER the
    # pre-merge snapshot, by design -- as the seed having been
    # corrupted, on every clinic that has one.
    entry = with_archived_columns(
        entry, archived_column_plan(entry, src_info[table]))
    if entry.get("fk_remap"):
        # the copy dropped remaps whose parent this dump lacks, so no
        # id map exists for them; the check has to drop them too
        entry = dict(entry, fk_remap={
            c: parent for c, parent in entry["fk_remap"].items()
            if parent in src_tables})
    cols = [c for c in entry.get("cols") or () if c in dst_info[table]]
    if not cols:
        return None
    return dict(entry, cols=cols)


def copy_content_parity(plain_query, src_schema: str, dst_schema: str,
                        src_info: Dict[str, Dict[str, dict]],
                        dst_info: Dict[str, Dict[str, dict]],
                        repairs: Optional[Dict[str, Sequence[str]]] = None,
                        archive_schema: Optional[str] = None,
                        details: Optional[List[str]] = None,
                        post_copy: Optional[Dict[str, PostCopy]] = None,
                        protect_charset_residuals: bool = True,
                        read_errors: Optional[List[str]] = None,
                        *, diagnostics=None, phase="P7",
                        ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) proving every copied row's target twin
    holds the values the copy wrote. `details`, when given, collects the
    KEYS of the differing rows for the run's private details file -- they
    are PHI-correlating and never reach the report. The optional post_copy
    mapping supplies expected values for audited changes after copying.

    `row_parity` counts copy-class tables; this reads them. A table it
    cannot pair row-for-row is reported UNCHECKED rather than passed:
    "we could not look" and "we looked and it was fine" are different
    answers, and only one of them is a verification.
    """
    ok, bad = [], []
    unreadable = bad if read_errors is None else read_errors
    repairs = repairs or {}
    with o19debug.operation(diagnostics, phase, "read schemas for copied value checks",
                            {"source_schema": src_schema, "target_schema": dst_schema}):
        src_tables = schema_tables(plain_query, src_schema)
        dst_keys = primary_key_columns(plain_query, dst_schema)

    def unchecked(table: str, why: str) -> None:
        # loud, and in the PASSING list: a table whose values cannot be
        # compared is not a failed import, and refusing one for a
        # structural reason the operator cannot change would block every
        # import rather than the unsound ones. It must never read as a
        # verification, hence the prefix.
        ok.append(UNCHECKED_PREFIX + "{0}: {1}".format(table, why))

    for table, entry in sorted(o19map_schema.TABLES.items()):
        if entry["class"] != "copy" or table not in src_tables:
            continue
        if table not in dst_info or table not in src_info:
            unreadable.append("{0}: values could not be checked (missing staged or target column definitions)"
                              .format(table))
            continue
        entry = value_check_entry(table, entry, src_info, dst_info, src_tables,
                                  protect_charset_residuals)
        if entry is None:
            continue
        cols = entry["cols"]
        if table in POST_ETL_REWRITTEN:
            unchecked(table, POST_ETL_REWRITTEN[table])
            continue
        context = (_table_diagnostic(src_schema, table, dst_schema, table, entry, src_info[table],
                                     dst_info[table], cols, archive_schema)
                   if diagnostics else {})
        reason = _unpairable_reason(table, entry, dst_keys.get(table) or [],
                                    dst_info[table])
        if reason:
            try:
                with o19debug.operation(diagnostics, phase, "compare keyless copied values", context) as observed:
                    failures = copy_multiset_parity(plain_query, table, entry, src_schema, dst_schema,
                        dst_info[table], set(repairs.get(table) or ()), archive_schema, allow_appended=True)
                    if observed is not None:
                        observed["mismatch_checks"] = len(failures)
                if failures:
                    bad.extend(failures)
                else:
                    ok.append("{0} (copy): exact multiset values and multiplicity match".format(table))
            except (RuntimeError, ValueError, IndexError, TypeError) as exc:
                unreadable.append("{0}: keyless values could not be verified ({1})".format(table, _query_reason(exc)))
            continue
        overrides = (post_copy or {}).get(table)
        key = dst_keys[table]
        chunk = entry.get("chunk_by")
        # The chunked copy preserves source IDs. Also detect a missing row
        # even if an unrelated extra target row kept the table counts equal.
        check_missing = bool(chunk) and table not in o19billing.TABLES
        repaired = set(repairs.get(table) or ())
        args = (table, entry, src_schema, dst_schema, dst_info[table], key,
                repaired, archive_schema)
        sql = copy_value_mismatch_sql(*args, include_missing=check_missing, post_copy=overrides)
        try:
            n = 0
            with o19debug.operation(diagnostics, phase, "find copied value check ranges", {"source_schema": src_schema,
                                    "source_table": table}, chunk, scope="range discovery") as observed:
                windows = check_windows(plain_query, src_schema, table, entry, src_info[table])
                if observed is not None:
                    observed["selected_scope"] = "whole table" if windows == (None,) else "ID ranges"
            for window in windows:
                with o19debug.operation(diagnostics, phase, "compare copied values", context, chunk, window,
                                        scope="whole table") as observed:
                    count, = window_aggregates(plain_query, sql, table + " values", chunk, window, 1)
                    if observed is not None:
                        observed["mismatched_rows"] = count
                if count and details is not None and n < DETAIL_ROWS:
                    projection = (", ".join(written_expr(entry, col, dst_info[table], repaired, archive_schema)
                                            for col in key) if check_missing else key_projection(key, "d"))
                    keys_sql = copy_value_mismatch_sql(*args, select=projection, include_missing=check_missing,
                                                       window=window, post_copy=overrides)
                    operation = o19debug.operation(diagnostics, phase, "collect mismatch details", context, chunk, window)
                    details.extend(detail_lines(plain_query, table, "copy", keys_sql, key, DETAIL_ROWS - n,
                                                operation=operation))
                n += count
        except Exception as exc:                      # noqa: BLE001
            unreadable.append("{0}: values could not be checked ({1})".format(
                table, _query_reason(exc)))
            continue
        if n:
            bad.append(
                "{0}: {1} copied row(s) whose target twin does not hold "
                "the value the copy wrote".format(table, n))
        elif overrides:
            ok.append("{0} (copy): copied values and the documented post-copy changes match"
                      .format(table))
        else:
            ok.append("{0} (copy): every twin holds the copied value"
                      .format(table))
    return ok, bad


def _unpairable_reason(table: str, entry: dict, key: Sequence[str],
                       dst_cols: Dict[str, dict]) -> Optional[str]:
    """Why a copy table's rows cannot be paired with their twins, or
    None.

    Reported, never skipped silently: a table nobody could check is not
    a table that passed."""
    if not key:
        return "the target table has no primary key to pair rows on"
    missing = [k for k in key if k not in dst_cols]
    if missing:
        return ("the target's primary key names {0}, which "
                "information_schema does not describe".format(
                    ", ".join(missing)))
    uncopied = [k for k in key if k not in (entry.get("cols") or ())]
    if uncopied:
        return ("primary key column(s) {0} are not copied, so a staging "
                "row has no addressable twin".format(", ".join(uncopied)))
    return None


def _key_match(key: Sequence[str], left: str, right: str) -> str:
    """NULL-safe equality on every primary-key column between two
    aliases. The key is the target's own PK, so its columns are NOT
    NULL; `<=>` is used anyway, for one equality operator across every
    check in this file."""
    return " AND ".join("{0}.{2} <=> {1}.{2}".format(left, right, ident(k))
                        for k in key)


def merge_seed_change_sql(table: str, dst_schema: str, archive_schema: str,
                          dst_cols: Dict[str, dict], key: Sequence[str],
                          cols: Sequence[str],
                          select: Optional[str] = None,
                          exclude: Optional[str] = None,
                          clinic_won: Optional[Tuple[str, Sequence[str]]] = None,
                          post_copy: Optional[PostCopy] = None
                          ) -> str:
    """Pre-merge target rows that are gone, or no longer hold what they
    held.

    "CARLOS's seed wins on a shared natural key" is the merge's whole
    policy, and the row counts cannot see it: a merge that overwrote
    every seed row with the clinic's values moves the same number of
    rows. `preseed_table` is what makes the claim checkable at all --
    after the insert a seed row and an appended row are both just live
    rows.

    `cols` excludes the `import_archived_` columns: the merge's own
    `archived_backfill_statement` writes those onto exactly these rows,
    by design. `merge_backfill_mismatch_sql` makes that write its own
    claim rather than leaving it unexamined.

    `clinic_won` is (predicate on `p`, columns) for a `clinic_wins`
    table: on a seed row the predicate names -- one a clinic-customised
    row won -- those columns hold the clinic's values by design, and
    `clinic_wins_mismatch_sql` checks them instead. Every other column of
    that row, and every column of every other seed row, must still be
    CARLOS's.

    `post_copy` names the snapshot values a documented later step changed
    on purpose (`post_copy_expr`); its conditions read the live row `d`."""
    won_pred, won_cols = clinic_won or (None, ())

    def held(c: str) -> str:
        return post_copy_expr(post_copy, c, "p.{0}".format(ident(c)))

    same = " AND ".join(
        value_comparison(c, held(c), dst_cols[c])
        for c in cols if c not in won_cols) or "TRUE"
    won_same = [value_comparison(c, held(c), dst_cols[c])
                for c in cols if c in won_cols]
    if won_pred and won_same:
        same = "{0} AND ({1} OR ({2}))".format(
            same, won_pred, " AND ".join(won_same))
    # LEFT JOIN, not a semi-join: a seed row the import DELETED is as
    # much a violation as one it edited, and only the outer join sees it
    where = "(d.{0} IS NULL OR NOT ({1}))".format(ident(key[0]), same)
    if exclude:
        # rows a LATER phase deliberately removed from the target: the
        # `property` prune can match a CARLOS seed row too, and without
        # this the import's own declared deletion reads as the seed
        # having been destroyed
        where += " AND NOT ({0})".format(exclude)
    return ("SELECT {0} FROM `{1}`.{2} p LEFT JOIN `{3}`.{4} d ON {5} "
            "WHERE {6}".format(
                select or "COUNT(*)", archive_schema,
                ident(preseed_table(table)), dst_schema, ident(table),
                _key_match(key, "d", "p"), where))


def merge_appended_mismatch_sql(table: str, entry: dict, src_schema: str,
                                dst_schema: str, archive_schema: str,
                                dst_cols: Dict[str, dict],
                                key: Sequence[str],
                                repaired: Optional[set] = None,
                                select: Optional[str] = None,
                                post_copy: Optional[PostCopy] = None) -> str:
    """Appended clinic rows whose live row does NOT hold the value the
    merge's own INSERT produced (or the value a documented later step
    recorded for a column `post_copy` names: `post_copy_expr`).

    Appended, not merged-away: the `NOT EXISTS` against the pre-merge
    snapshot drops every row CARLOS's seed won, whose target values are
    the seed's by design.

    The pairing differs by table shape, and must:

    * with a surrogate PK the insert let AUTO_INCREMENT assign the id,
      so the only thing that knows which live row a staging row became
      is the id map -- and the map is deliberately twin-aware, pairing
      the n-th staging row on a key with the n-th target row on it. The
      join reads `s`.`<pk>` exactly as `idmap_statements` does.
    * without one, the manifest guarantees the natural key IS the
      primary key (the generator refuses any other shape), so the
      natural-key join pairs one row with one row.

    The surrogate itself is left out of the comparison: the merge
    deliberately did not carry the clinic's id, and `idmap_changed_count`
    reports how many moved."""
    surrogate = entry.get("surrogate_pk")
    cols = [c for c in entry["cols"] if c != surrogate]
    same = " AND ".join(
        value_comparison(c, post_copy_expr(post_copy, c, written_expr(
            entry, c, dst_cols, repaired, archive_schema)), dst_cols[c])
        for c in cols)
    if surrogate:
        pair = ("JOIN `{0}`.{1} m ON m.old_id <=> s.{2} JOIN `{3}`.{4} d "
                "ON d.{2} <=> m.new_id".format(
                    archive_schema, ident(idmap_table(table)),
                    ident(surrogate), dst_schema, ident(table)))
    else:
        pair = "JOIN `{0}`.{1} d ON {2}".format(
            dst_schema, ident(table),
            merge_join(entry, archive_schema, dst_cols))
    where = ("NOT EXISTS (SELECT 1 FROM `{0}`.{1} p WHERE {2}) AND NOT "
             "({3})".format(archive_schema, ident(preseed_table(table)),
                            _key_match(key, "p", "d"), same))
    if entry.get("merge_exclude"):
        # rows the insert never carried cannot be checked against it
        where += " AND NOT ({0})".format(entry["merge_exclude"])
    return ("SELECT {0} FROM `{1}`.{2} s {3} WHERE {4}".format(
        select or "COUNT(*)", src_schema, ident(table), pair, where))


def merge_backfill_mismatch_sql(table: str, entry: dict, src_schema: str,
                                dst_schema: str, archive_schema: str,
                                key: Sequence[str],
                                dst_cols: Optional[Dict[str, dict]] = None,
                                select: Optional[str] = None) -> str:
    """Seed rows that had a clinic twin on the natural key but do not
    carry that twin's `import_archived_` values.

    This is requirement B's half of the merge: the clinic's other
    columns on a key CARLOS's seed won are dropped from the live row by
    policy, and `archived_backfill_statement` is what keeps them
    reachable instead of orphaned.

    Phrased as "no matching staging row agrees" rather than "every
    matching staging row agrees", because a clinic table may hold TWINS
    on the natural key: the backfill's `UPDATE ... JOIN` assigns from
    one of them and the server does not say which, so demanding all of
    them would report a mismatch the import cannot avoid."""
    archived = entry.get("archived_cols") or {}
    same = " AND ".join(
        value_comparison(t, "s.{0}".format(ident(src)), dst_cols[t]) if dst_cols and t in dst_cols
        else "d.{0} <=> s.{1}".format(ident(t), ident(src))
        for t, src in sorted(archived.items()))
    # `dst_cols` for the same reason archived_backfill_statement passes
    # it: merge_join sanitizes the key expressions only when it has the
    # target's column info, and a check that pairs on the UNsanitized
    # key (a zero date, an out-of-set enum) would pair rows the write
    # did not -- and report the write wrong for a difference of its own
    join = merge_join(entry, archive_schema, dst_cols)
    excl = (" AND NOT ({0})".format(entry["merge_exclude"])
            if entry.get("merge_exclude") else "")
    twin = ("SELECT 1 FROM `{0}`.{1} s WHERE {2}{3}".format(
        src_schema, ident(table), join, excl))
    return ("SELECT {0} FROM `{1}`.{2} d WHERE EXISTS (SELECT 1 FROM "
            "`{3}`.{4} p WHERE {5}) AND EXISTS ({6}) AND NOT EXISTS "
            "({6} AND {7})".format(
                select or "COUNT(*)", dst_schema, ident(table),
                archive_schema, ident(preseed_table(table)),
                _key_match(key, "p", "d"), twin, same))


def clinic_won_predicate(table: str, entry: dict, src_schema: str,
                         archive_schema: str,
                         dst_cols: Optional[Dict[str, dict]] = None,
                         alias: str = "p") -> str:
    """TRUE when the row at `alias` (the pre-merge snapshot, by default)
    shares its key with a clinic row that is not stock -- a seed row the
    clinic-wins update wrote."""
    return "EXISTS (SELECT 1 FROM {0} s WHERE {1})".format(
        clinic_wins_source(table, entry, src_schema, archive_schema,
                           dst_cols),
        merge_join(entry, archive_schema, dst_cols, dst_alias=alias))


def clinic_wins_mismatch_sql(table: str, entry: dict, src_schema: str,
                             dst_schema: str, archive_schema: str,
                             dst_cols: Dict[str, dict],
                             repaired: Optional[set] = None,
                             select: Optional[str] = None,
                             post_copy: Optional[PostCopy] = None) -> str:
    """Seed rows a clinic-customised row won whose live `clinic_wins`
    columns do NOT hold the value `clinic_wins_statement` wrote -- the
    same source rows (one per key), the same written expressions -- or
    the value a documented later step recorded (`post_copy_expr`)."""
    cols = clinic_wins_columns(entry, dst_cols)
    same = " AND ".join(
        value_comparison(c, post_copy_expr(post_copy, c, written_expr(
            entry, c, dst_cols, repaired, archive_schema)), dst_cols[c])
        for c in cols) or "TRUE"
    return ("SELECT {0} FROM {1} s JOIN `{2}`.{3} d ON {4} WHERE {5} AND "
            "NOT ({6})".format(
                select or "COUNT(*)",
                clinic_wins_source(table, entry, src_schema, archive_schema,
                                   dst_cols),
                dst_schema, ident(table),
                merge_join(entry, archive_schema, dst_cols),
                preseed_exists(table, entry, archive_schema), same))


def ordered_columns(plain_query, schema: str
                    ) -> Dict[str, List[Tuple[str, str]]]:
    """`{table: [(column, DATA_TYPE)]}` in ORDINAL_POSITION order.

    Separate from `introspect_columns`, which builds a dict per table and
    so cannot promise an order. Column ORDER is part of a content digest:
    two sides hashing the same columns in different sequences are not
    comparing the same thing, and would disagree on a faithful copy."""
    out: Dict[str, List[Tuple[str, str]]] = {}
    for row in plain_query(
            "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM "
            "information_schema.COLUMNS WHERE TABLE_SCHEMA = '{0}' "
            "ORDER BY TABLE_NAME, ORDINAL_POSITION".format(schema)):
        if len(row) >= 3 and row[0]:
            out.setdefault(row[0], []).append((row[1], row[2]))
    return out


def seed_exclusion(table: str, prefixes: Sequence[str],
                   keys: Sequence[str]) -> Optional[str]:
    """The predicate naming the pre-merge rows a LATER phase deliberately
    removes from the target, or None.

    Only `property` has one: P6 prunes the removed modules' rows, and
    the prune's LIKE matches on NAME, so it can take a CARLOS seed row
    as readily as a clinic one. The seed claim has to know that, or the
    import's own declared deletion reads as the seed having been
    destroyed. Addressed to `p`, the snapshot -- that is the side the
    seed claim asks about."""
    if table != "property" or not (prefixes or keys):
        return None
    return pruned_property_predicate(prefixes or (), keys or (),
                                     alias="p")


def merge_content_parity(plain_query, src_schema: str, dst_schema: str,
                         archive_schema: str,
                         src_info: Dict[str, Dict[str, dict]],
                         dst_info: Dict[str, Dict[str, dict]],
                         repairs: Optional[Dict[str, Sequence[str]]] = None,
                         details: Optional[List[str]] = None,
                         pruned_property_prefixes: Sequence[str] = (),
                         pruned_property_keys: Sequence[str] = (),
                         protect_charset_residuals: bool = True,
                         post_copy: Optional[Dict[str, PostCopy]] = None,
                         ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) for the merge class, which `row_parity`
    can only count.

    A merge table's live rows come from two places, and the counts
    cannot tell them apart. Three claims, each checkable only against
    the pre-merge snapshot `etl_merge_table` takes:

    1. the CARLOS seed rows are still exactly as they were (the merge's
       policy is that they WIN, which is a claim about values);
    2. every appended clinic row holds what the merge's own INSERT
       produced, paired through the id map when the id had to move;
    3. every seed row that beat a clinic row carries that row's values
       in its `import_archived_` columns -- requirement B's promise that
       nothing is orphaned.

    A table this cannot pair is reported UNCHECKED rather than passed:
    "we could not look" and "we looked and it was fine" are different
    answers, and only one of them is a verification.

    `post_copy` is the copy check's: a documented step that changed live
    values after the merge (the phone conversion, on `property`) tells the
    seed, clinic-wins and appended claims what each changed column must
    now hold, so the table is checked rather than excused by name.
    """
    ok, bad = [], []
    repairs = repairs or {}
    src_tables = schema_tables(plain_query, src_schema)
    arch_columns = ordered_columns(plain_query, archive_schema)
    dst_keys = primary_key_columns(plain_query, dst_schema)

    def unchecked(table: str, why: str) -> None:
        ok.append(UNCHECKED_PREFIX + "{0}: {1}".format(table, why))

    def count(table: str, sql: str) -> Optional[int]:
        try:
            return int(plain_query(sql)[0][0])
        except Exception as exc:                      # noqa: BLE001
            bad.append("{0}: values could not be checked ({1})".format(
                table, _query_reason(exc)))
            return None

    for table, entry in sorted(o19map_schema.TABLES.items()):
        if entry["class"] != "merge" or table not in src_tables:
            continue
        if table not in dst_info or table not in src_info:
            continue        # absent at this patch level: row_parity's
        entry = value_check_entry(table, entry, src_info, dst_info, src_tables,
                                  protect_charset_residuals)
        if entry is None:
            continue
        if table in POST_ETL_REWRITTEN:
            unchecked(table, POST_ETL_REWRITTEN[table])
            continue
        key = dst_keys.get(table) or []
        reason = _unpairable_reason(table, entry, key, dst_info[table])
        if reason:
            unchecked(table, reason)
            continue
        preseed = arch_columns.get(preseed_table(table))
        if not preseed:
            # an import run before this snapshot existed, or one whose
            # merge phase has not reached this table
            unchecked(table, "no pre-merge snapshot at {0}.{1}, so the "
                             "seed rows and the appended rows cannot be "
                             "told apart".format(archive_schema,
                                                 preseed_table(table)))
            continue
        _merge_table_parity(plain_query, table, entry, src_schema,
                            dst_schema, archive_schema, dst_info[table],
                            key, [c for c, _t in preseed],
                            set(repairs.get(table) or ()),
                            arch_columns, ok, bad, unchecked, count,
                            details, seed_exclusion(
                                table, pruned_property_prefixes,
                                pruned_property_keys),
                            post_copy=(post_copy or {}).get(table))
    return ok, bad


def _merge_table_parity(plain_query, table: str, entry: dict,
                        src_schema: str, dst_schema: str,
                        archive_schema: str, dst_cols: Dict[str, dict],
                        key: Sequence[str], preseed_cols: Sequence[str],
                        repaired: set,
                        arch_columns: Dict[str, List[Tuple[str, str]]],
                        ok: List[str], bad: List[str],
                        unchecked, count,
                        details: Optional[List[str]] = None,
                        exclude: Optional[str] = None,
                        post_copy: Optional[PostCopy] = None) -> None:
    """The three merge claims for one table. Separate from the loop so
    each claim reads as one paragraph rather than one more nesting
    level. `post_copy` (one table's) reaches every claim that compares a
    live value, through `post_copy_expr`."""
    changed = (" apart from the documented post-copy changes"
               if post_copy else "")
    archived = entry.get("archived_cols") or {}
    # only columns BOTH sides have: the snapshot is taken after the
    # `import_archived_` columns are added, but an import from an older
    # carlos-ctl may have taken it before, and a missing column would
    # make the statement an error rather than an answer
    seed_cols = [c for c in sorted(dst_cols)
                 if c in preseed_cols and c not in archived]
    won_cols = clinic_wins_columns(entry, dst_cols)
    clinic_won = ((clinic_won_predicate(table, entry, src_schema,
                                        archive_schema, dst_cols), won_cols)
                  if won_cols else None)
    if not seed_cols:
        unchecked(table, "the pre-merge snapshot shares no comparable "
                         "column with the live table")
    else:
        n = count(table, merge_seed_change_sql(
            table, dst_schema, archive_schema, dst_cols, key, seed_cols,
            exclude=exclude, clinic_won=clinic_won, post_copy=post_copy))
        if n:
            bad.append("{0}: {1} pre-merge CARLOS row(s) were removed or "
                       "changed by the import; the merge must leave the "
                       "seed alone".format(table, n))
            if details is not None:
                # from `p`: a seed row the import DELETED has no `d` side
                details.extend(detail_lines(
                    plain_query, table, "merge/seed",
                    merge_seed_change_sql(
                        table, dst_schema, archive_schema, dst_cols, key,
                        seed_cols, select=key_projection(key, "p"),
                        exclude=exclude, clinic_won=clinic_won,
                        post_copy=post_copy), key))
        elif n == 0:
            ok.append("{0} (merge): the CARLOS seed rows are unchanged"
                      .format(table) + (" apart from the clinic-customised "
                                        "values that won" if won_cols
                                        else "") + changed)

    if won_cols:
        n = count(table, clinic_wins_mismatch_sql(
            table, entry, src_schema, dst_schema, archive_schema, dst_cols,
            repaired, post_copy=post_copy))
        if n:
            bad.append("{0}: {1} seed row(s) a clinic-customised row won do "
                       "not hold the clinic's values".format(table, n))
            if details is not None:
                details.extend(detail_lines(
                    plain_query, table, "merge/clinic-wins",
                    clinic_wins_mismatch_sql(
                        table, entry, src_schema, dst_schema,
                        archive_schema, dst_cols, repaired,
                        select=key_projection(key, "d"),
                        post_copy=post_copy), key))
        elif n == 0:
            ok.append("{0} (merge): every seed row a clinic-customised row "
                      "won holds the clinic's values".format(table)
                      + (", or their documented post-copy change"
                         if post_copy else ""))

    surrogate = entry.get("surrogate_pk")
    if surrogate and not arch_columns.get(idmap_table(table)):
        unchecked(table, "no id map at {0}.{1}, so an appended row "
                         "cannot be paired with the staging row it came "
                         "from".format(archive_schema, idmap_table(table)))
    else:
        n = count(table, merge_appended_mismatch_sql(
            table, entry, src_schema, dst_schema, archive_schema,
            dst_cols, key, repaired, post_copy=post_copy))
        if n:
            bad.append("{0}: {1} appended row(s) do not hold the value "
                       "the merge wrote".format(table, n))
            if details is not None:
                details.extend(detail_lines(
                    plain_query, table, "merge/appended",
                    merge_appended_mismatch_sql(
                        table, entry, src_schema, dst_schema,
                        archive_schema, dst_cols, key, repaired,
                        select=key_projection(key, "d"),
                        post_copy=post_copy), key))
        elif n == 0:
            ok.append("{0} (merge): every appended row holds the value "
                      "the merge wrote".format(table)
                      + (", or its documented post-copy change"
                         if post_copy else ""))

    if not archived:
        return
    n = count(table, merge_backfill_mismatch_sql(
        table, entry, src_schema, dst_schema, archive_schema, key,
        dst_cols))
    if n:
        bad.append("{0}: {1} seed row(s) beat a clinic row whose values "
                   "their import_archived_ columns do not carry"
                   .format(table, n))
        if details is not None:
            details.extend(detail_lines(
                plain_query, table, "merge/backfill",
                merge_backfill_mismatch_sql(
                    table, entry, src_schema, dst_schema, archive_schema,
                    key, dst_cols, select=key_projection(key, "d")), key))
    elif n == 0:
        ok.append("{0} (merge): every seed row that beat a clinic row "
                  "carries its archived values".format(table))


def preserved_content_parity(plain_query, src_schema: str, dst_schema: str,
                             archive_schema: str, archived_copy_tables=(),
                             ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) proving each preserved table arrived
    with the same VALUES, not merely the same number of rows.

    `preserved_parity` counts. A copy that moved the right NUMBER of rows
    with the wrong values passes it, and until this existed nothing in
    the import could tell the two apart. The preserved copies are the
    easiest place to say so exactly: `archive_statements` builds each one
    with `CREATE TABLE ... LIKE` and `INSERT ... SELECT *`, so both sides
    carry identical columns in identical order with identical types, and
    the claim is plain equality -- no transform, no tolerance, nothing to
    model.

    An EMPTY staging table is digested too, which `preserved_parity`
    skips: a preserved copy holding rows the clinic never had is as much
    a fault as one missing them, and the count-only check cannot see it
    because it stops at "nothing to lose".
    """
    ok, bad = [], []
    src_tables = schema_tables(plain_query, src_schema)
    arch_tables = schema_tables(plain_query, archive_schema)
    dst_tables = schema_tables(plain_query, dst_schema)
    columns = {
        src_schema: ordered_columns(plain_query, src_schema),
        archive_schema: ordered_columns(plain_query, archive_schema),
        dst_schema: ordered_columns(plain_query, dst_schema),
    }

    def digest(schema: str, table: str, spec: Sequence[Tuple[str, str]]
               ) -> o19digest.Digest:
        return o19digest.Digest.from_row(plain_query(o19digest.digest_sql(
            schema, table, [c for c, _t in spec], dict(spec)))[0])

    for table in sorted(src_tables):
        entry = o19map_schema.TABLES.get(table)
        cls = entry["class"] if entry else "unknown"
        archived_copy = table in archived_copy_tables
        if entry and cls not in PRESERVED_CLASSES + ("merge",) and not archived_copy:
            continue        # copy: row_parity's business
        spec = columns[src_schema].get(table)
        if not spec:
            continue        # a table with no columns cannot be hashed
        homes = [(archive_schema, table, arch_tables)]
        if cls not in ARCHIVE_ONLY_CLASSES and not archived_copy:
            homes.append((dst_schema, archived_table(table), dst_tables))
        homes = [(schema, name, present) for schema, name, present in homes
                 if name in present]
        if not homes:
            continue        # preserved_parity owns "there is no copy"
        try:
            expected = digest(src_schema, table, spec)
        except Exception as exc:                      # noqa: BLE001
            bad.append("{0}: staging could not be digested ({1})".format(
                table, _query_reason(exc)))
            continue
        for schema, name, _present in homes:
            shape = _shape_difference(spec, columns[schema].get(name) or [])
            if shape:
                bad.append("{0}: {1}.{2} {3}".format(table, schema, name,
                                                     shape))
                continue
            try:
                actual = digest(schema, name, spec)
            except Exception as exc:                  # noqa: BLE001
                bad.append("{0}: {1}.{2} could not be digested ({3})"
                           .format(table, schema, name,
                                   _query_reason(exc)))
                continue
            problems = o19digest.compare(
                "{0}.{1}".format(schema, name), expected, actual)
            if problems:
                bad.append("{0}: {1}".format(table, problems[0]))
            else:
                ok.append("{0} ({1}): {2}.{3} holds the same {4} row(s), "
                          "value for value".format(table, cls, schema,
                                                   name, expected.rows))
    return ok, bad


def _query_reason(exc: Exception) -> str:
    """The last line of a failed query's error, and nothing else: the
    statement itself may name a clinic's table and is already in the
    caller's message."""
    text = str(exc).strip()
    return text.splitlines()[-1] if text else "no reason given"


def _shape_difference(expected: Sequence[Tuple[str, str]],
                      actual: Sequence[Tuple[str, str]]) -> Optional[str]:
    """Why two column lists cannot be digested against each other, or
    None.

    `CREATE TABLE ... LIKE` makes these identical by construction, so any
    difference here means the copy was not built the way the ETL builds
    it -- which is a finding, not a reason to compare anyway."""
    if len(expected) != len(actual):
        return ("has {0} column(s) where staging has {1}"
                .format(len(actual), len(expected)))
    for (want_c, want_t), (got_c, got_t) in zip(expected, actual):
        if want_c != got_c:
            return ("has `{0}` where staging has `{1}` (column order "
                    "differs)".format(got_c, want_c))
        if (want_t or "").lower() != (got_t or "").lower():
            return ("column `{0}` is {1} where staging has {2}"
                    .format(got_c, got_t, want_t))
    return None


def measurement_mapping_parity(plain_query, dst_schema: str, archive_schema: str,
                               src_info: dict, dst_info: dict,
                               details: List[str]) -> Tuple[List[str], List[str]]:
    """Reject ambiguous flowsheet destinations introduced by the mapping merge.

    Match MeasurementMapDao.findMeasurements under the default identifier-only
    setting. Multiple physical rows for the same type and instruction do not
    change filing. Compare the live map to its pre-merge snapshot with the
    same live measurement types on each side, so this check attributes changes
    to the new map merge, independently of the existing type merge.
    """
    map_table, type_table = "measurementMap", "measurementType"
    entry = o19map_schema.TABLES.get(map_table, {})
    if (entry.get("merge_keys") != ["lab_type", "ident_code", "loinc_code"]
            or map_table not in src_info):
        return [], []
    if not {map_table, type_table} <= dst_info.keys():
        return [], ["measurementMap: cannot verify filing destinations without both target tables"]

    live_map = f"{ident(dst_schema)}.{ident(map_table)}"
    seed_map = f"{ident(archive_schema)}.{ident(preseed_table(map_table))}"
    types = f"{ident(dst_schema)}.{ident(type_table)}"

    def filing_destinations(maps: str) -> str:
        return (
            "SELECT DISTINCT a.`ident_code` AS identifier, "
            "BINARY b.`ident_code` AS measurement_type, "
            "BINARY t.`measuringInstruction` AS instruction "
            f"FROM {maps} a JOIN {maps} b ON a.`loinc_code` = b.`loinc_code` "
            f"JOIN {types} t ON t.`type` = b.`ident_code` "
            "WHERE b.`lab_type` = 'FLOWSHEET' AND a.`name` LIKE '%' "
            "AND a.`ident_code` <> ''")

    # MariaDB groups incoming identifiers with their database collation,
    # just as the DAO does, but type and instruction are written verbatim.
    query = (
        f"WITH live AS ({filing_destinations(live_map)}), "
        f"seed AS ({filing_destinations(seed_map)}), "
        "ambiguous AS (SELECT identifier FROM live GROUP BY identifier HAVING COUNT(*) > 1), "
        "introduced AS (SELECT DISTINCT l.identifier FROM live l JOIN ambiguous a "
        "ON a.identifier = l.identifier WHERE NOT EXISTS (SELECT 1 FROM seed s "
        "WHERE s.identifier = l.identifier AND s.measurement_type = l.measurement_type "
        "AND s.instruction <=> l.instruction)) "
        "SELECT identifier FROM introduced")
    try:
        count = int(plain_query(f"SELECT COUNT(*) FROM ({query}) conflicts")[0][0])
        if count:
            identifiers = plain_query(f"{query} ORDER BY identifier LIMIT {DETAIL_ROWS}")
    except Exception as exc:  # noqa: BLE001
        issue = "measurementMap: filing destinations could not be verified ({0})".format(
            _query_reason(exc))
        details.append(issue)
        return [], [issue]
    if not count:
        return ["measurementMap: no ambiguous flowsheet destinations were introduced"], []
    details.extend(f"measurementMap: ambiguous flowsheet identifier {row[0]!r}" for row in identifiers)
    return [], [f"measurementMap: {count} identifier(s) gained ambiguous flowsheet destinations; "
                "review content-details.txt, resolve the mappings with the clinic, then "
                "rehearse the corrected source against a fresh target"]


#: the Disease Registry table whose entries name a code in a code table
DX_REGISTRY_TABLE = "dxresearch"


def dx_orphan_sql(schema: str, coding_system: str, code_table: str,
                  select: Optional[str] = None,
                  src_schema: Optional[str] = None, *, lookup_exists: bool = True) -> str:
    """Live Disease Registry entries coded in `coding_system` whose code
    has no row in `code_table` (carlos issue #6479 C).

    The predicate is the registry's own join, read in reverse: CARLOS
    lists an entry only where `dxresearch_code` equals the code table's
    self-named column, `status <> 'D'` and `coding_system` names the
    table (DxresearchDAOImpl.findResearchAndCodingSystemByDemographic...),
    compared under the columns' own collations as that query compares
    them. An entry this finds is in the database but missing from the
    patient's Disease Registry, from decision support and from flowsheet
    selection, with no message anywhere.

    When the target lookup is absent, every active entry in this coding system
    is an orphan. Given `src_schema`, only entries whose code had a row
    in the clinic's own OSCAR 19 table are included."""
    sql = ("SELECT {0} FROM `{1}`.{2} d WHERE d.`coding_system` = '{3}' "
           "AND d.`status` <> 'D'".format(
               select or "COUNT(*)", schema, ident(DX_REGISTRY_TABLE),
               _sql_str(coding_system)))
    if lookup_exists:
        sql += (" AND NOT EXISTS (SELECT 1 FROM `{0}`.{1} c WHERE "
                "c.{1} = d.`dxresearch_code`)".format(schema, ident(code_table)))
    if src_schema:
        sql += (" AND EXISTS (SELECT 1 FROM `{0}`.{1} o WHERE o.{2} = "
                "d.`dxresearch_code`)".format(src_schema, ident(code_table),
                                              ident(code_table)))
    return sql


def dx_code_parity(plain_query, src_schema: str, dst_schema: str,
                   dst_info: Dict[str, Dict[str, dict]],
                   src_tables: Optional[set] = None,
                   details: Optional[List[str]] = None
                   ) -> Tuple[List[str], List[str]]:
    """(ok_lines, failure_lines): every live Disease Registry entry has a
    row in its coding system's code table (carlos issue #6479 C).

    A failure, not a content difference `--accept content-migration` can
    wave through: the entry is silently missing from the chart. It holds
    until the missing code is added to the CARLOS lookup table and
    --resume verifies again. Entries whose code had
    no row in the clinic's own table either were equally hidden in
    OSCAR 19; they are counted separately so the line says which the
    import caused. The report gets counts; the codes go to the private
    details file, with how many entries carry each."""
    ok, bad = [], []
    tables = getattr(o19map_schema, "DX_CODE_TABLES", None) or {}
    registry = dst_info.get(DX_REGISTRY_TABLE) or {}
    if not {"coding_system", "status", "dxresearch_code"} <= set(registry):
        return ok, bad
    if not tables:
        ok.append("{0}: registry visibility could not be checked because the CARLOS "
                  "manifest has no diagnosis lookup rules".format(DX_REGISTRY_TABLE))
        return ok, bad
    for coding_system, table in sorted(tables.items()):
        lookup_exists = table in dst_info
        try:
            n = int(plain_query(dx_orphan_sql(
                dst_schema, coding_system, table, lookup_exists=lookup_exists))[0][0])
            lost = 0
            if n and (src_tables is None or table in src_tables):
                lost = int(plain_query(dx_orphan_sql(
                    dst_schema, coding_system, table,
                    src_schema=src_schema, lookup_exists=lookup_exists))[0][0])
        except Exception as exc:                      # noqa: BLE001
            bad.append("{0} ({1}): the registry-code check could not be "
                       "read ({2})".format(DX_REGISTRY_TABLE, coding_system,
                                           _query_reason(exc)))
            continue
        if not n:
            if lookup_exists:
                ok.append("{0} ({1}): every registry entry has a row in {2}"
                          .format(DX_REGISTRY_TABLE, coding_system, table))
            continue
        if lookup_exists:
            bad.append(
                "{0} ({1}): {2} registry entr(ies) name a code with no row in "
                "{3} ({4} had one in OSCAR 19, {5} did not), so CARLOS does not "
                "list them in the Disease Registry or use them for decision "
                "support. Add the missing code rows to {3} and re-run with "
                "--resume (codes in the details file).".format(
                    DX_REGISTRY_TABLE, coding_system, n, table, lost, n - lost))
        else:
            bad.append(
                "{0} ({1}): {2} registry entr(ies) have no lookup table {3} "
                "({4} had a code row in OSCAR 19, {5} did not). "
                "Restore the CARLOS lookup table, add the missing code rows, "
                "and re-run with --resume (codes in the details file).".format(
                    DX_REGISTRY_TABLE, coding_system, n, table, lost, n - lost))
        if details is not None:
            try:
                rows = plain_query(dx_orphan_sql(
                    dst_schema, coding_system, table,
                    select="d.`dxresearch_code`, COUNT(*)", lookup_exists=lookup_exists)
                    + " GROUP BY d.`dxresearch_code` ORDER BY "
                      "d.`dxresearch_code` LIMIT {0}".format(DETAIL_ROWS))
            except Exception as exc:                  # noqa: BLE001
                details.append("{0} ({1}): codes unavailable ({2})".format(
                    DX_REGISTRY_TABLE, coding_system, _query_reason(exc)))
            else:
                details.append("{0} ({1}): codes with no row in {2}: {3}"
                               .format(DX_REGISTRY_TABLE, coding_system,
                                       table, ", ".join(
                                           "{0} ({1} entr(ies))".format(
                                               r[0], r[1]) for r in rows)
                                       or "none returned"))
    return ok, bad


def preserved_parity(plain_query, src_schema: str, dst_schema: str,
                     archive_schema: str, archived_copy_tables=()) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) proving no staging row was orphaned.

    `row_parity` checks the tables CARLOS has a home for. This checks the
    rest -- archive, removed-module (`drop`), reference and the
    unclassified tables a clinic's own fork carries -- by counting each
    one in staging and in every home it is supposed to have reached:
    `o19_archive`.`<table>` always, and `<target>`.`import_archived_
    <table>` for everything but `reference`.

    Counting, not assuming. Until this existed the archive schema had
    never been row-verified at all, and `--cleanup` was allowed to drop
    staging on the strength of a verification that had not looked at it.

    An empty staging table is not preserved and is not a mismatch: there
    is nothing to lose. A table that HOLDS ROWS and has no verified home
    is the mismatch this function exists to name."""
    ok, bad = [], []
    src_tables = schema_tables(plain_query, src_schema)
    arch_tables = schema_tables(plain_query, archive_schema)
    dst_tables = schema_tables(plain_query, dst_schema)

    def count(schema: str, table: str) -> int:
        return int(plain_query("SELECT COUNT(*) FROM `{0}`.{1}".format(
            schema, ident(table)))[0][0])

    for table in sorted(src_tables):
        entry = o19map_schema.TABLES.get(table)
        cls = entry["class"] if entry else "unknown"
        archived_copy = table in archived_copy_tables
        if entry and cls not in PRESERVED_CLASSES + ("merge",) and not archived_copy:
            continue        # copy: row_parity's business
        src_n = count(src_schema, table)
        if src_n == 0:
            continue
        homes = [(archive_schema, table, arch_tables)]
        if cls not in ARCHIVE_ONLY_CLASSES and not archived_copy:
            homes.append((dst_schema, archived_table(table), dst_tables))
        counts = []
        for schema, name, present in homes:
            if name not in present:
                bad.append("{0}: {1} staging row(s) and no copy at {2}.{3}"
                           .format(table, src_n, schema, name))
                counts = None
                break
            counts.append((schema, name, count(schema, name)))
        if counts is None:
            continue
        wrong = [(schema, name, n) for schema, name, n in counts
                 if n != src_n]
        if wrong:
            bad.append("{0}: staging {1} row(s), but {2}".format(
                table, src_n, "; ".join(
                    "{0}.{1} holds {2}".format(schema, name, n)
                    for schema, name, n in wrong)))
        else:
            ok.append("{0} ({1}): staging {2} -> {3}".format(
                table, cls, src_n, ", ".join(
                    "{0}.{1} {2}".format(schema, name, n)
                    for schema, name, n in counts)))
    return ok, bad


def other_answers_parity(plain_query, src_schema: str, dst_schema: str,
                         archive_schema: str, src_info: Dict[str, Dict[str, dict]]
                         ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines): both archives hold exactly the answers that the copy
    left out (`etl_other_answers`), compared row by row and value by value."""
    table = o19forms.ROURKE[1]
    entry = o19forms.with_parents(table, o19map_schema.TABLES.get(table, {}), src_info)
    copied = o19forms.copied_rows(table, entry, src_schema)
    if copied is None or table not in src_info or not ({o19forms.ROURKE[0], o19forms.R2020} & set(src_info)):
        return [], []
    others = "NOT " + copied
    expected = int(plain_query("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE {2}".format(
        src_schema, table, others))[0][0])
    if not expected:
        return [], []
    bad = []
    for schema, name in ((archive_schema, table), (dst_schema, archived_table(table))):
        place = "{0}.{1}".format(schema, name)
        if name not in schema_tables(plain_query, schema):
            bad.append("{0}: {1} answer(s) outside the copy, and no archive at {2}".format(table, expected, place))
            continue
        held = int(plain_query("SELECT COUNT(*) FROM `{0}`.`{1}`".format(schema, name))[0][0])
        changed = o19forms.changed_rows(plain_query, src_schema, schema, table, src_info[table], where=others,
                                        name=name)
        if held != expected or changed:
            bad.append("{0}: {1} answer(s) outside the copy, but {2} holds {3}, and {4} are missing or "
                       "changed".format(table, expected, place, held, changed))
    if bad:
        return [], bad
    return ["{0}: {1} answer(s) outside the copy -> {2}.{0}, {3}.{4}, every value matches".format(
        table, expected, archive_schema, dst_schema, archived_table(table))], []


def archived_column_exclusions(table: str,
                               pruned_property_prefixes: Sequence[str] = (),
                               pruned_property_keys: Sequence[str] = ()
                               ) -> List[str]:
    """Staging-side predicates (alias `s`) for rows whose preserved
    column has no target value BY DESIGN, so the archived-column parity
    must not expect one.

    Kept separate from the query so the tolerance is a value a test can
    assert on rather than a substring of generated SQL, and so it stays
    beside the two writers it mirrors: `merge_statement` /
    `archived_backfill_statement` skip `merge_exclude` rows, and
    `o19roles.property_prune_statements` deletes the pruned target rows
    after the merge."""
    entry = o19map_schema.TABLES.get(table) or {}
    out = []
    if entry.get("merge_exclude"):
        out.append(entry["merge_exclude"])
    if table == "property" and (pruned_property_prefixes
                                or pruned_property_keys):
        out.append(pruned_property_predicate(
            pruned_property_prefixes or (), pruned_property_keys or ()))
    return out


def archived_column_parity(plain_query, src_schema: str, dst_schema: str,
                           pruned_property_prefixes: Sequence[str] = (),
                           pruned_property_keys: Sequence[str] = (),
                           archive_schema: Optional[str] = None,
                           billing_generations=(),
                           ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) for the `import_archived_` COLUMNS.

    A row count cannot see a column: a copy that named the prefixed
    column but fed it the wrong expression -- or fed it nothing --
    passes `row_parity` unchanged. So each preserved column is counted
    where it is not NULL, on both sides, and the two must agree.

    Equality, not "at least": the rows the target holds beyond the copy
    (CARLOS seeds a merge kept, the break-glass administrator) have no
    source column to fill from, so they are NULL and contribute to
    neither side.

    The staging side subtracts the same two populations `row_parity`
    subtracts, and for the same reason -- a deliberate deletion is not a
    mismatch. Three merge tables carry preserved columns
    (`property`, `secObjectName`, `lst_gender`), and two of them are
    exactly the tables with a tolerance:

    * `property` -- the roles post-step prunes removed-module rows from
      the TARGET after the merge, taking their `import_archived_`
      values with them; their staging twins are still there.
    * `merge_exclude` rows -- never inserted by `merge_statement` and
      deliberately skipped by `archived_backfill_statement`, so they
      have no target value to count.

    Without these, a clinic whose dump has a non-null
    `property.lastUpdateDate` on any pruned key -- which is the ordinary
    case, the column being a timestamp -- fails P4 parity AFTER a
    complete and correct copy, and parity is not overridable."""
    ok, bad = [], []
    src_info = introspect_columns(plain_query, src_schema)
    dst_info = introspect_columns(plain_query, dst_schema)
    for table in sorted(dst_info):
        if table not in src_info:
            continue
        for target in sorted(dst_info[table]):
            if not target.startswith(ARCHIVED_PREFIX):
                continue
            source = target[len(ARCHIVED_PREFIX):]
            staged = {c.lower() for c in src_info[table]}
            if source.lower() not in staged:
                # the column was preserved by an earlier run against a
                # dump that carried it; this one does not, so there is
                # nothing to compare it against
                continue
            # alias `s`: both exclusion predicates are written
            # against the staging alias, like every other parity query
            src_sql = ("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE "
                       "s.`{2}` IS NOT NULL".format(
                           src_schema, table, source))
            for predicate in archived_column_exclusions(
                    table, pruned_property_prefixes, pruned_property_keys):
                src_sql += " AND NOT ({0})".format(predicate)
            if table in billing_generations:
                src_sql += " AND " + o19billing.retained_predicate(table, archive_schema)
            selected = o19chart.active(o19chart.fit(table, o19map_schema.TABLES.get(table, {}), src_info[table]))
            if selected:
                src_sql += " AND " + selected
            src_n = int(plain_query(src_sql)[0][0])
            surplus = twin_surplus(plain_query, table, source, src_sql,
                                   src_schema, archive_schema,
                                   dst_info[table])
            src_n -= surplus
            dst_n = int(plain_query(
                "SELECT COUNT(*) FROM `{0}`.`{1}` WHERE `{2}` IS NOT NULL"
                .format(dst_schema, table, target))[0][0])
            line = ("{0}.{1}: {2} value(s) preserved as {3}".format(
                table, source, src_n, target))
            if surplus:
                # named, never subtracted quietly: these rows ARE
                # migrated, to `o19_archive` alone, and requirement B is
                # that nothing leaves without being counted somewhere
                line += ("; {0} twin value(s) on a key CARLOS's seed won "
                         "kept in {1}.{2} only (one live column, one "
                         "seed row)".format(surplus, src_schema, table))
            if src_n == dst_n:
                ok.append(line)
            else:
                bad.append("{0}.{1}: {2} non-null value(s) in staging, {3} "
                           "in {4}.{5}".format(table, source, src_n, dst_n,
                                               dst_schema, target))
    return ok, bad


def twin_surplus(plain_query, table: str, source: str, src_sql: str,
                 src_schema: str, archive_schema: Optional[str] = None,
                 dst_cols: Optional[Dict[str, dict]] = None) -> int:
    """How many of a merge table's non-null `source` values cannot reach
    the live column because a twin already claimed it.

    A clinic table can hold two rows on the same natural key -- neither
    side puts a UNIQUE index on `property(name, provider_no)` -- and one
    live `import_archived_` column on one row cannot hold both. The
    surplus keeps its `o19_archive` copy alone, which is the same policy
    a seed-overridden merge row already has.

    Counted as (rows) minus (twin groups) over the SAME predicate the
    staging count uses, and grouped by the same columns
    `backfill_source` partitions on, so the check and the write agree by
    construction. Before this the two disagreed: the check counted rows
    and the write could land only one per group, so an ordinary clinic
    failed P4 row parity -- which no flag clears -- on a correct
    import."""
    entry = o19map_schema.TABLES.get(table) or {}
    if entry.get("class") != "merge":
        return 0
    partition = merge_twin_partition(entry, archive_schema, dst_cols)
    if not partition:
        return 0
    # only where CARLOS's seed won the key: twins on a key the seed does
    # NOT hold are BOTH appended by the merge, each with its own values,
    # so nothing is surplus there. The staging side is normalised the
    # way the join normalises it -- raw, a `provider_no` of '' never
    # matches the seed's NULL and the seed row is not found at all.
    seeded = preseed_exists(table, entry, archive_schema, dst_alias="s",
                            source_exprs=partition)
    if not seeded:
        return 0
    body = src_sql.split(" FROM ", 1)[1] + " AND " + seeded
    groups = int(plain_query(exact_key_statement(
        entry, "SELECT COUNT(*) FROM (SELECT 1 FROM {0} GROUP BY {1}) g"
        .format(body, ", ".join(partition))))[0][0])
    rows = int(plain_query(exact_key_statement(
        entry, "SELECT COUNT(*) FROM " + body))[0][0])
    return max(0, rows - groups)


def row_parity(plain_query, src_schema: str, dst_schema: str,
               admin_user: Optional[str] = None,
               admin_provider_no: Optional[str] = None,
               appended: Optional[Dict[str, int]] = None,
               dst_info: Optional[Dict[str, Dict[str, dict]]] = None,
               archive_schema: Optional[str] = None,
               pruned_property_prefixes: Optional[Sequence[str]] = None,
               pruned_property_keys: Optional[Sequence[str]] = None,
               billing_generations=(),
               appended_where: Optional[Dict[str, Tuple[str, str]]] = None,
               ) -> Tuple[List[str], List[str]]:
    """(ok_lines, mismatch_lines) comparing staging vs target counts for
    every copy-class table, and merge tables in reverse.

    Half the verification: the tables CARLOS has a home for. The other
    half is `preserved_parity` (archive, removed-module, reference and
    unclassified tables) and `archived_column_parity` (the columns), and
    a caller that runs only this one has not checked that nothing was
    orphaned -- see `o19import._row_parity`, which runs all three.

    The tolerated deltas are the break-glass
    admin's own rows, counted exactly on the target (provider, security,
    secUserRole), and the rows the roles post-step recorded appending
    (`appended`, from its ledger) — which must equal the target rows that
    have no staging twin. Every other table — the seed-delete tables
    included — must match to the row.

    `appended_where` is `{table: (step, predicate on d)}` for a table
    whose `appended` count another step recorded (the phone conversion's
    `demographicExt` rows): the ledger is named after that step, and every
    twinless row must also satisfy the predicate -- the step adds rows of
    named keys only, so a twinless row of any other key is not its."""
    ok, bad = [], []
    appended = appended or {}
    appended_where = appended_where or {}
    src_tables = schema_tables(plain_query, src_schema)
    # The copy reduced every entry to the columns this dump actually
    # carries (effective_entry); parity has to compare the same shape or
    # merge_missing_count_sql emits `s.<column>` for a column a lower
    # patch level does not have. That fails AFTER the copy has completed
    # and been declared unoverridable, which is the worst possible moment
    # to discover a manifest/dump mismatch.
    src_info = introspect_columns(plain_query, src_schema)
    for table, entry in sorted(o19map_schema.TABLES.items()):
        # Even without a staged demographicExt the conversion can insert
        # notes and preferences. Every target row then needs an explanation.
        staged = table in src_tables
        if not staged and table not in appended_where:
            continue
        if entry["class"] in ("copy", "merge") and table in src_info:
            entry, _notes = effective_entry(table, entry, src_info[table],
                                            src_tables)
            entry = o19forms.with_parents(table, entry, src_info)
        if entry.get("fk_remap"):
            # the copy dropped remaps whose parent is absent from this
            # dump, so no id map exists for them: the parity join must
            # drop them too or it references a table that was never made
            entry = dict(entry, fk_remap={
                c: parent for c, parent in entry["fk_remap"].items()
                if parent in src_tables})
        if entry["class"] == "merge" and missing_merge_keys(
                entry, src_info.get(table, {})):
            # the ETL pre-check refuses this dump outright; parity is also
            # callable on its own, and broken SQL is a worse answer than a
            # named mismatch
            bad.append("{0}: merge key(s) {1} absent from this dump — "
                       "parity cannot check it".format(
                           table, ", ".join(missing_merge_keys(
                               entry, src_info.get(table, {})))))
            continue
        if entry["class"] == "merge" and dst_info is not None \
                and table in dst_info:
            # the reverse of the merge's anti-join: every staging row (the
            # excluded removed-module rows aside) must have a target twin;
            # the property rows the roles step pruned again are not twins
            exclude = None
            if table == "property" and (pruned_property_prefixes
                                        or pruned_property_keys):
                exclude = pruned_property_predicate(
                    pruned_property_prefixes or (),
                    pruned_property_keys or ())
            elif table == "encounterForm":
                # the roles step deletes the menu entries naming a form
                # table CARLOS removed (o19roles.roles_prune_encounter_
                # forms). Same predicate, so parity tolerates EXACTLY the
                # rows the prune removes and not one more -- and it is
                # re-evaluated here rather than read from a ledger, so a
                # row the prune missed still fails.
                exclude = pruned_encounter_form_predicate(dst_schema)
            missing = int(plain_query(merge_missing_count_sql(
                table, entry, src_schema, dst_schema, dst_info[table],
                archive_schema, exclude))[0][0])
            if missing:
                bad.append("{0}: {1} staging row(s) have no target twin "
                           "after the merge".format(table, missing))
            else:
                ok.append("{0}: merged, every staging row present"
                          .format(table))
            continue
        if entry["class"] != "copy":
            continue
        src_n = int(plain_query("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
            src_schema, table))[0][0]) if staged else 0
        dst_n = int(plain_query("SELECT COUNT(*) FROM `{0}`.`{1}`".format(
            dst_schema, table))[0][0])
        expected = src_n
        note = ""
        if table in billing_generations:
            expected = int(plain_query("SELECT COUNT(*) FROM {0}.{1}".format(
                ident(archive_schema), ident(o19billing.helper(table))))[0][0])
            note = " ({0} source generation row(s) archive-only)".format(src_n - expected)
        copied = o19forms.copied_rows(table, entry, src_schema) if staged else None
        if copied:
            expected = int(plain_query("SELECT COUNT(*) FROM `{0}`.`{1}` s WHERE {2}".format(
                src_schema, table, copied))[0][0])
            if expected != src_n:
                what = "chart revision(s)" if o19chart.HISTORY in entry else "other answer(s)"
                note = " ({0} {1} archived)".format(src_n - expected, what)
        if admin_user and admin_provider_no:
            sql = admin_row_count_sql(table, dst_schema, admin_user,
                                      admin_provider_no)
            if sql:
                admin_rows = int(plain_query(sql)[0][0])
                expected += admin_rows
                note = " (+{0} break-glass admin row(s))".format(admin_rows)
        if table in appended:
            recorded = int(appended[table])
            step, allowed = appended_where.get(table, ("roles", None))
            source = src_schema if staged else None
            sql = appended_row_count_sql(table, source, dst_schema, (dst_info or {}).get(table))
            twinless = int(plain_query(sql)[0][0]) if sql else 0
            expected += recorded
            note += " (+{0} synthesised row(s))".format(recorded)
            if twinless != recorded:
                bad.append("{0}: {1} target row(s) without a staging twin, "
                           "but the {3} ledger recorded {2}".format(
                               table, twinless, recorded, step))
                continue
            if allowed and sql:
                strays = int(plain_query(appended_row_count_sql(
                    table, source, dst_schema,
                    (dst_info or {}).get(table), unless=allowed))[0][0])
                if strays:
                    bad.append("{0}: {1} target row(s) without a staging "
                               "twin are not rows the {2} adds".format(
                                   table, strays, step))
                    continue
            limit = APPENDED_ROW_MAX.get(table)
            if limit is not None and twinless > limit:
                # the ledger measures the same anti-join, so it agrees with
                # itself by construction; the step's own upper bound is
                # what catches a write that ran twice
                bad.append("{0}: {1} target row(s) without a staging twin, "
                           "but the roles step synthesises at most {2}"
                           .format(table, twinless, limit))
                continue
        line = "{0}: staging {1} -> target {2}{3}".format(
            table, src_n, dst_n, note)
        (ok if dst_n == expected else bad).append(line)
    return ok, bad

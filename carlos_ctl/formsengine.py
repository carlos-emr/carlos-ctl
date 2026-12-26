# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""`carlos-ctl forms convert-engine`: MyISAM to Aria for one historical source.

Some historical form tables are too wide for InnoDB and were created with
MyISAM, which a crash can damage. Aria holds the same rows and recovers after a
crash. This command converts one such table, on an explicit order only: no
installation, import or migration starts it.

The original table is authoritative until the end and is never written to. A
shadow table gets a copy; both are compared by row count, CHECKSUM TABLE and a
SHA-256 over every column of every row. Then one RENAME TABLE exchanges the two
names. The original stays under another name, is compared again, and is deleted
only by a later --finish. An interruption at any point leaves either the
original or the verified copy under the table's name, or no table under it for
the moment of the exchange, which the next run repairs first.

Only counts, digests and table names are shown. The backup contains the
records and is readable by root only.
"""

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from typing import List, Optional

from . import dbops, formsdb, phones, util
from .formsdb import Database, literal, quoted
from .formsjson import FormsError
from .formsroot import sync_directory
from .util import log, warn

WORKSPACE = os.path.join(util.STATE, "forms-conversion")
NOT_CONFIRMED = 2
_SOURCE, _TARGET = "MyISAM", "Aria"
#: Exact copies need the values as they are: zero dates, identifier 0 and all.
_EXACT = "SET SESSION sql_mode='NO_AUTO_VALUE_ON_ZERO,ALLOW_INVALID_DATES', lock_wait_timeout=30;\n"


@dataclass(frozen=True)
class Content:
    """Proof of what a table holds, without holding any of it."""
    rows: int
    checksum: str
    digest: str
    definition: str
    next_id: Optional[int]

    def differences(self, other: "Content") -> List[str]:
        names = {"rows": "row count", "checksum": "CHECKSUM TABLE", "digest": "content of the rows",
                 "definition": "table definition", "next_id": "next identifier"}
        return [text for name, text in names.items() if getattr(self, name) != getattr(other, name)]


class Conversion:
    def __init__(self, database: Database, table: str, workspace: Optional[str] = None):
        self.database, self.table = database, table
        mark = hashlib.sha256(f"{database.schema}.{table}".encode()).hexdigest()[:12]
        self.shadow, self.original = f"nfnew_{mark}", f"nfold_{mark}"
        self.scratch = f"{database.schema[:40]}_nfcheck_{mark}"
        self.directory = os.path.join(workspace or WORKSPACE, f"{database.schema}.{table}")

    # --- facts -----------------------------------------------------------------

    def engine(self, table: str) -> Optional[str]:
        return self.database.tables().get(table)

    def content(self, table: str, database: Optional[Database] = None) -> Content:
        database = database or self.database
        name = quoted(table)
        columns = database.rows(["COLUMN_NAME", "DATA_TYPE"], "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = "
                                f"DATABASE() AND BINARY TABLE_NAME = BINARY {literal(table)} ORDER BY ORDINAL_POSITION")
        key = ", ".join(quoted(column) for column in self._primary_key(database, table))
        digest, count = hashlib.sha256(), 0
        cells = ", ".join(_cell(column, kind) for column, kind in columns)
        for line in database.execute(f"SELECT SHA2(CONCAT({cells}), 256) FROM {name} ORDER BY {key};").splitlines():
            if not re.fullmatch("[0-9a-f]{64}", line):
                raise FormsError(f"a row of {table} is too large to compare (max_allowed_packet)")
            digest.update(line.encode("ascii"))
            count += 1
        checksum = database.execute(f"CHECKSUM TABLE {name} EXTENDED;").split("\t")[-1].strip()
        definition = database.execute(f"SHOW CREATE TABLE {name};").split("\t", 1)[1].strip()
        # Between the name of the table and its engine: columns, keys and checks.
        body = definition[definition.index("\n"):definition.rindex("\n) ENGINE=")]
        collation, comment, following = database.rows(
            ["TABLE_COLLATION", "TABLE_COMMENT", "AUTO_INCREMENT"], "FROM information_schema.TABLES WHERE "
            f"TABLE_SCHEMA = DATABASE() AND BINARY TABLE_NAME = BINARY {literal(table)}")[0]
        definition = json.dumps([body, collation, comment])
        return Content(count, checksum, digest.hexdigest(), hashlib.sha256(definition.encode("utf-8")).hexdigest(),
                       following)

    @staticmethod
    def _primary_key(database: Database, table: str) -> List[str]:
        return [name for name, in database.rows(
            ["COLUMN_NAME"], "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND INDEX_NAME = "
            f"'PRIMARY' AND BINARY TABLE_NAME = BINARY {literal(table)} ORDER BY SEQ_IN_INDEX")]

    def check(self, table: str) -> None:
        answer = self.database.execute(f"CHECK TABLE {quoted(table)} EXTENDED;").splitlines()
        if not answer or not re.search(r"\tstatus\t(OK|Table is already up to date)$", answer[-1]):
            raise FormsError(f"CHECK TABLE reports a problem with {table}: {answer[-1] if answer else 'no answer'}")

    # --- preflight ---------------------------------------------------------------

    def preflight(self, stopped: bool = True) -> None:
        database, table = self.database, self.table
        if table not in {relation["table"] for source in formsdb.sources(database).values()
                         for relation in source.relations.values()}:
            raise FormsError(f"{table} is not a table of a historical source of this site "
                             "('carlos-ctl forms status' lists them)")
        problems = []
        engines = dict(database.rows(["ENGINE", "SUPPORT"], "FROM information_schema.ENGINES"))
        if engines.get(_TARGET, "NO") not in ("YES", "DEFAULT"):
            problems.append(f"this MariaDB has no {_TARGET} engine")
        if not self._primary_key(database, table):
            problems.append("it has no primary key, so its rows cannot be compared one by one")
        for what, count in (
                ("triggers", "FROM information_schema.TRIGGERS WHERE EVENT_OBJECT_SCHEMA = DATABASE() AND BINARY EVENT_OBJECT_TABLE"),
                ("partitions", "FROM information_schema.PARTITIONS WHERE PARTITION_NAME IS NOT NULL AND TABLE_SCHEMA = "
                 "DATABASE() AND BINARY TABLE_NAME"),
                ("generated columns", "FROM information_schema.COLUMNS WHERE IFNULL(GENERATION_EXPRESSION, '') <> '' AND "
                 "TABLE_SCHEMA = DATABASE() AND BINARY TABLE_NAME")):
            if int(database.value("COUNT(*)", f"{count} = BINARY {literal(table)}")):
                problems.append(f"it has {what}, which this command does not convert")
        others = int(database.value("COUNT(*)", "FROM information_schema.PROCESSLIST WHERE ID <> CONNECTION_ID() "
                                    "AND (DB = DATABASE() OR COMMAND LIKE 'Binlog Dump%')"))
        if others and stopped:
            problems.append(f"{others} other connections use this database or replicate it; stop them first")
        elif others:
            log(f"{others} connections use this database now; the conversion needs all of them closed")
        size = int(database.value("IFNULL(DATA_LENGTH, 0) + IFNULL(INDEX_LENGTH, 0)", "FROM information_schema.TABLES "
                                  f"WHERE TABLE_SCHEMA = DATABASE() AND BINARY TABLE_NAME = BINARY {literal(table)}"))
        # The shadow table, its indexes and MariaDB's temporary files; the backup with hexadecimal text.
        for place, needed in ((str(database.value("@@datadir")), 3 * size), (self.directory, 4 * size)):
            free = shutil.disk_usage(_existing(place)).free
            if free < needed + (256 << 20):
                problems.append(f"{place} needs {(needed >> 20) + 256} MiB and has {free >> 20} MiB free")
        if problems:
            raise FormsError(f"{table} cannot be converted:\n" + "\n".join(f"  {text}" for text in problems))
        self.check(table)

    # --- the steps ---------------------------------------------------------------

    def recover(self) -> None:
        """Put the original back if a run ended in the middle of the exchange of names."""
        tables = self.database.tables()
        if self.table in tables:
            return
        if self.original not in tables:
            raise FormsError(f"this database has no table {self.table}")
        warn(f"an earlier run ended while the names were exchanged; {self.table} is the original again")
        self.database.execute(f"RENAME TABLE {quoted(self.original)} TO {quoted(self.table)};")

    def backup(self, before: Content) -> str:
        """Export the table and prove the file by loading it into a scratch schema.

        mariadb-dump is not used: it rounds FLOAT values and its file turns an
        impossible historical date into a zero date when it is loaded.
        """
        for directory in (os.path.dirname(self.directory), self.directory):
            if not os.path.isdir(directory):
                os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
        for name in os.listdir(self.directory):
            if name.endswith(".partial"):
                os.unlink(os.path.join(self.directory, name))
        path = os.path.join(self.directory, f"{self.table}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.sql")
        partial = path + ".partial"
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with open(fd, "w", encoding="utf-8") as out:
            self._export(out)
            out.write(f"-- Complete: {before.rows} rows\n")
            out.flush()
            os.fsync(out.fileno())
        self._prove(partial, before)
        os.rename(partial, path)
        sync_directory(self.directory)
        return path

    def _export(self, out) -> None:
        """Write SQL that creates the same table with the same rows."""
        name = quoted(self.table)
        columns = self.database.rows(
            ["COLUMN_NAME", "DATA_TYPE", "CHARACTER_SET_NAME"], "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = "
            f"DATABASE() AND BINARY TABLE_NAME = BINARY {literal(self.table)} ORDER BY ORDINAL_POSITION")
        head = f"INSERT INTO {name} ({', '.join(quoted(column) for column, _, _ in columns)}) VALUES ("
        values = ", ',', ".join(_written(self.table, *column) for column in columns)
        definition = self.database.execute(f"SHOW CREATE TABLE {name};").split("\t", 1)[1].strip()
        out.write(f"-- {self.table}, exported by carlos-ctl\nSET NAMES utf8mb4;\nSET SESSION time_zone='+00:00';\n"
                  f"{_EXACT}{definition};\n")
        out.flush()
        done = self.database.client(
            ["-N", "-B", "--raw", "--quick", "--default-character-set=utf8mb4", self.database.schema],
            input=f"SET SESSION time_zone='+00:00';\nSELECT CONCAT({literal(head)}, {values}, ');') FROM {name};",
            stdout=out, stderr=util.subprocess.PIPE)
        if done.returncode:
            raise FormsError(f"the backup of {self.table} failed: {_cause(util.mariadb_error(done))}")

    def _prove(self, path: str, before: Content) -> None:
        """Load the dump into a scratch schema and compare everything."""
        scratch = Database(self.scratch, client=self.database.client)
        self.database.execute(f"DROP DATABASE IF EXISTS {quoted(self.scratch)}; CREATE DATABASE {quoted(self.scratch)};")
        try:
            with open(path, "rb") as fh:
                loaded = self.database.client(["--default-character-set=utf8mb4", self.scratch], stdin=fh,
                                              capture_output=True)
            if loaded.returncode:
                raise FormsError(f"the backup cannot be loaded: {_cause(util.mariadb_error(loaded))}")
            differences = before.differences(self.content(self.table, scratch))
            if differences:
                raise FormsError(f"the backup differs from {self.table} in: {', '.join(differences)}")
        finally:
            self.database.execute(f"DROP DATABASE IF EXISTS {quoted(self.scratch)};")

    def copy(self, before: Content) -> None:
        shadow, table = quoted(self.shadow), quoted(self.table)
        self.database.execute(
            _EXACT + f"DROP TABLE IF EXISTS {shadow};\nCREATE TABLE {shadow} LIKE {table};\n"
            f"ALTER TABLE {shadow} ENGINE={_TARGET} ROW_FORMAT=PAGE TRANSACTIONAL=1;")
        if self.engine(self.shadow) != _TARGET:
            raise FormsError(f"MariaDB did not create an {_TARGET} table")
        # Named, because an invisible column is not part of *.
        columns = ", ".join(quoted(column) for column, in self.database.rows(
            ["COLUMN_NAME"], "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND BINARY TABLE_NAME = "
            f"BINARY {literal(self.table)} ORDER BY ORDINAL_POSITION"))
        following = "" if before.next_id is None else f"ALTER TABLE {shadow} AUTO_INCREMENT = {int(before.next_id)};"
        try:
            self.database.execute(
                _EXACT + f"LOCK TABLES {table} READ, {shadow} WRITE;\n"
                f"INSERT INTO {shadow} ({columns}) SELECT {columns} FROM {table};\nUNLOCK TABLES;\n{following}"
                f"FLUSH TABLES {shadow};")
        except formsdb.Unreachable as exc:
            raise FormsError(f"{self.table} could not be copied: {_cause(str(exc))}. "
                             "It is still the unchanged original.") from None
        self.check(self.shadow)
        self.expect(self.shadow, before)

    def expect(self, table: str, expected: Content) -> None:
        differences = expected.differences(self.content(table))
        if differences:
            raise FormsError(f"the {_TARGET} copy differs from the original in: {', '.join(differences)}. "
                             f"{self.table} is still the unchanged original.")

    def exchange(self, before: Content) -> None:
        """Give the copy the name of the table, and take it back if anything differs."""
        table, shadow, original = quoted(self.table), quoted(self.shadow), quoted(self.original)
        self.database.execute(_EXACT + f"RENAME TABLE {table} TO {original}, {shadow} TO {table};")
        try:
            # A write that slipped in before the exchange would be in the original only.
            differences = (before.differences(self.content(self.original))
                           + before.differences(self.content(self.table)))
            if differences or self.engine(self.table) != _TARGET:
                raise FormsError(f"after the exchange {', '.join(dict.fromkeys(differences)) or 'the engine'} differed")
        except FormsError as exc:
            self.database.execute(_EXACT + f"RENAME TABLE {table} TO {shadow}, {original} TO {table};")
            raise FormsError(f"{exc}; the original table is in use again") from None

    # --- the record of the conversion ----------------------------------------------

    def note(self, before: Content, backup: str) -> None:
        """Remember what was verified. --finish deletes the original only with this record."""
        path = os.path.join(self.directory, "verified.json")
        fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with open(fd, "w", encoding="utf-8") as out:
            json.dump({"table": self.table, "original": self.original, "rows": before.rows, "digest": before.digest,
                       "checksum": before.checksum, "backup": backup,
                       "verified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, out, indent=1)
            out.flush()
            os.fsync(out.fileno())
        os.replace(path + ".new", path)
        sync_directory(self.directory)

    def noted(self) -> dict:
        try:
            with open(os.path.join(self.directory, "verified.json"), encoding="utf-8") as fh:
                value = json.load(fh)
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}


def _cell(column: str, kind: str) -> str:
    """One column as unambiguous bytes: NULL, or its length and its exact value."""
    name = quoted(column)
    if kind == "float":
        value = f"CAST({name} AS DOUBLE)"  # the text of a FLOAT is rounded, that of a DOUBLE is not
    elif kind in ("enum", "set"):
        value = f"CONCAT({name} + 0, ':', CAST({name} AS BINARY))"  # an invalid entry is not a blank one
    else:
        value = f"CAST({name} AS BINARY)"
    return f"IFNULL(CONCAT(LENGTH({value}), ':', {value}), 'N')"


_NUMBERS = frozenset({"tinyint", "smallint", "mediumint", "int", "bigint", "decimal", "double"})
_TIMES = frozenset({"date", "time", "datetime", "timestamp", "year"})
_BYTES = frozenset({"binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"})


def _written(table: str, column: str, kind: str, charset: Optional[str]) -> str:
    """SQL that writes one column as a literal that means exactly the stored value."""
    name = quoted(column)
    if kind in _NUMBERS:
        value = name
    elif kind == "float":
        value = f"CAST({name} AS DOUBLE)"
    elif kind in ("enum", "set", "bit"):
        value = f"{name} + 0"
    elif kind in _TIMES:
        value = f"QUOTE({name})"
    elif charset or kind in _BYTES:
        introducer = literal(f"_{charset or 'binary'} X")
        value = f"CONCAT({introducer}, QUOTE(HEX({name})))"
    else:
        raise FormsError(f"{table}.{column} has the type {kind}, which this command cannot export")
    return f"IF({name} IS NULL, 'NULL', {value})"


def _cause(message: str) -> str:
    """The number of a MariaDB error only: its text can quote a value of the record."""
    found = re.search(r"ERROR \d+ \(\w+\)", message)
    return found.group() if found else "MariaDB gave no error number"


def _existing(path: str) -> str:
    while not os.path.isdir(path):
        path = os.path.dirname(path) or "/"
    return path


# --- the command ---------------------------------------------------------------

def convert(options) -> int:
    with dbops.database_write("forms convert-engine"):
        dbops.require_db_root()
        conversion = Conversion(formsdb.Database(), options.relation)
        if options.dry_run:
            return _preview(conversion)
        phones.require_stopped()
        if options.confirm != options.relation:
            warn(f"nothing was changed. This command replaces a clinical table; name it again to confirm: "
                 f"--confirm {options.relation}")
            return NOT_CONFIRMED
        conversion.recover()
        if options.revert:
            return _revert(conversion)
        if options.finish:
            return _finish(conversion)
        return _convert(conversion)


def _preview(conversion: Conversion) -> int:
    engine = conversion.engine(conversion.table)
    if engine is None:
        raise FormsError(f"this database has no table {conversion.table}")
    if engine == _TARGET:
        log(f"{conversion.table} already uses {_TARGET}; there is nothing to convert")
        return 0
    _require_engine(conversion, engine)
    conversion.preflight(stopped=False)
    log(f"{conversion.table} can be converted. Take a backup, stop CARLOS ('carlos-ctl stop') and run the "
        f"command with --confirm {conversion.table}")
    return 0


def _require_engine(conversion: Conversion, engine: Optional[str]) -> None:
    if engine != _SOURCE:
        raise FormsError(f"{conversion.table} uses {engine}; this command only converts {_SOURCE} to {_TARGET}")


def _convert(conversion: Conversion) -> int:
    table, engine = conversion.table, conversion.engine(conversion.table)
    set_aside = conversion.engine(conversion.original)
    if engine == _TARGET and set_aside is None:
        log(f"{table} already uses {_TARGET}; nothing was changed")
        return 0
    if engine == _TARGET:
        return _resume(conversion)
    _require_engine(conversion, engine)
    if set_aside is not None:
        raise FormsError(f"{table} uses {_SOURCE} and {conversion.original} exists as well. "
                         "This state is not one that this command creates; look at both tables.")
    conversion.preflight()
    log("reading the original")
    before = conversion.content(table)
    log(f"{table}: {before.rows} rows, sha256 {before.digest}")
    backup = conversion.backup(before)
    log(f"backup written and loaded again without a difference: {backup}")
    conversion.copy(before)
    log(f"the {_TARGET} copy has the same rows, definition and checksum")
    # Before the exchange, so that a run that ends right after it still counts as verified.
    conversion.note(before, backup)
    conversion.exchange(before)
    _explain(conversion)
    return 0


def _resume(conversion: Conversion) -> int:
    """The names were exchanged. The original must still be what was copied."""
    before = conversion.content(conversion.original)
    if conversion.noted().get("digest") != before.digest:
        differences = before.differences(conversion.content(conversion.table))
        if differences:
            raise FormsError(f"{conversion.table} and the original {conversion.original} differ in: "
                             f"{', '.join(differences)}. If nothing was saved since the conversion, --revert puts the "
                             "original back.")
        conversion.note(before, conversion.noted().get("backup", ""))
    log(f"{conversion.table} was converted before; nothing was changed")
    _explain(conversion)
    return 0


def _explain(conversion: Conversion) -> None:
    log(f"{conversion.table} uses {_TARGET}. The original is {conversion.original}.")
    log("Start CARLOS, open a few records and take a backup. Then '--finish' deletes the original. "
        "'--revert' puts it back as long as nothing was saved.")


def _revert(conversion: Conversion) -> int:
    if conversion.engine(conversion.original) is None:
        raise FormsError(f"there is no original of {conversion.table} to put back")
    differences = conversion.content(conversion.original).differences(conversion.content(conversion.table))
    if differences:
        raise FormsError(f"{conversion.table} has changed since the conversion ({', '.join(differences)}). "
                         "Putting the original back would lose what was saved.")
    table, shadow, original = quoted(conversion.table), quoted(conversion.shadow), quoted(conversion.original)
    conversion.database.execute(
        _EXACT + f"DROP TABLE IF EXISTS {shadow};\nRENAME TABLE {table} TO {shadow}, {original} TO {table};\n"
        f"DROP TABLE {shadow};")
    log(f"{conversion.table} is the original {conversion.engine(conversion.table)} table again")
    return 0


def _finish(conversion: Conversion) -> int:
    if conversion.engine(conversion.original) is None:
        log(f"no original of {conversion.table} is set aside; nothing was changed")
        return 0
    if conversion.engine(conversion.table) != _TARGET:
        raise FormsError(f"{conversion.table} does not use {_TARGET}; the original stays")
    noted, original = conversion.noted(), conversion.content(conversion.original)
    if noted.get("digest") != original.digest:
        raise FormsError(f"there is no record that this copy of {conversion.original} was verified. "
                         "Run the command without --finish first.")
    conversion.check(conversion.table)
    if conversion.content(conversion.table).rows < original.rows:
        raise FormsError(f"{conversion.table} has fewer rows than the original; the original stays")
    conversion.database.execute(f"DROP TABLE {quoted(conversion.original)};")
    log(f"the original was deleted. Its backup stays in {noted.get('backup') or conversion.directory}; "
        "delete that file yourself when the nightly backup has the converted table")
    return 0


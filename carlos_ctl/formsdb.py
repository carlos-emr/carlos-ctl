# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""What the database knows about native forms: which releases saved records
refer to, how many records there are, and where historical records are.

Only counts, names and keys are read. No query here returns an answer, a
patient, a record identifier or an author, so nothing of the kind can reach the
terminal, a log or a monitoring system. A table name never comes from a form
package: it comes from the site inventory, must be the exact name of a base
table of this schema, and is quoted only then.
"""

import itertools
import json
from dataclasses import dataclass, field, replace
from typing import Any, Collection, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import config, dbops, util
from .formsjson import FormsError, matches

#: Tables that hold clinical records of the engine. native_form_source is not one of them.
RECORD_TABLES = ("native_form_ledger", "native_form_note", "native_form_release", "native_form_instance",
                 "native_form_revision", "native_form_answer", "native_form_draft", "native_form_delivery")
SOURCE_TABLE = "native_form_source"
#: Where a record or unsaved work names the source that it belongs to.
_KEY_COLUMNS = (("native_form_instance", "source_key"), ("native_form_revision", "source_key"),
                ("native_form_draft", "base_source"), ("native_form_delivery", "record_source"),
                ("native_form_ledger", "native_table"))
_IDENTIFIER = "^[A-Za-z0-9_]{1,64}$"  # some old form tables have columns such as 24UAValue
_UPDATE_USER = "carlos-ctl"


class Unreachable(FormsError):
    """The database did not answer. What it would have said is unknown."""


def quoted(name: str) -> str:
    if not matches(_IDENTIFIER, name):
        raise FormsError(f"{name[:80]!r} is not a plain table or column name")
    return f"`{name}`"


def literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return f"'{util.sql_escape(str(value))}'"


class Database:
    """The clinical schema through the root socket, as every verb of this tool uses it."""

    def __init__(self, schema: Optional[str] = None, client=None):
        self.schema = schema or config.load().db_name
        self.client = client or dbops.db_root
        self._columns: Dict[str, Dict[str, dict]] = {}

    def execute(self, sql: str) -> str:
        cp = self.client(["-N", "-B", "--raw", "--default-character-set=utf8mb4", self.schema],
                          input="SET SESSION time_zone='+00:00', sql_mode='STRICT_ALL_TABLES';\n" + sql,
                          capture_output=True)
        if cp.returncode != 0:
            raise Unreachable(f"the database query failed: {util.mariadb_error(cp)}")
        return cp.stdout or ""

    def rows(self, columns: Sequence[str], rest: str) -> List[list]:
        """Rows of `SELECT <columns> <rest>`. Each row travels as one JSON line, so no value can break it."""
        text = self.execute(f"SELECT JSON_ARRAY({', '.join(columns)}) {rest}")
        return [json.loads(line) for line in text.splitlines() if line]

    def value(self, expression: str, rest: str = "") -> Any:
        rows = self.rows([expression], rest)
        return rows[0][0] if rows else None

    def tables(self) -> Dict[str, str]:
        """Base tables of the schema and their storage engine."""
        # MariaDB leaves out a table that another session is changing, with a warning only. The list of names has it.
        names = {name for name, in self.rows(["TABLE_NAME"], "FROM information_schema.TABLES "
                                             "WHERE TABLE_SCHEMA = DATABASE()")}
        known = self.rows(["TABLE_NAME", "TABLE_TYPE", "ENGINE"], "FROM information_schema.TABLES "
                          "WHERE TABLE_SCHEMA = DATABASE()")
        busy = names - {name for name, _, _ in known}
        if busy:
            raise Unreachable(f"another session is changing {', '.join(sorted(busy))}; try again")
        return {name: engine for name, kind, engine in known if kind == "BASE TABLE"}

    def indexed(self) -> Set[Tuple[str, str]]:
        """Table and column, in lower case, wherever a usable index begins with that column."""
        return {(table, column.lower()) for table, column in self.rows(
            ["TABLE_NAME", "COLUMN_NAME"],
            "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND SEQ_IN_INDEX = 1 "
            "AND INDEX_TYPE = 'BTREE' AND IGNORED = 'NO' AND SUB_PART IS NULL")}

    def columns(self, table: str) -> Dict[str, dict]:
        self.read_columns([table])
        return self._columns[table]

    def read_columns(self, tables: Iterable[str]) -> None:
        """Read the columns of many tables with one query. They are read once for each run of the tool."""
        wanted = sorted(set(tables) - self._columns.keys())
        if not wanted:
            return
        self._columns.update({table: {} for table in wanted})
        for table, name, kind, extra in self.rows(
                ["TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "EXTRA"], "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = "
                f"DATABASE() AND BINARY TABLE_NAME IN ({', '.join('BINARY ' + literal(table) for table in wanted)})"):
            self._columns[table][name] = {"type": kind.lower(), "automatic": "auto_increment" in extra.lower()}


# --- releases that saved records need ----------------------------------------

@dataclass
class Reference:
    """One release that saved records refer to."""
    digest: str
    form: str
    release: str = ""
    label: str = ""
    records: int = 0
    drafts: int = 0
    #: The tables with these records, if the forms that CARLOS had before this engine wrote
    #: them. Those releases have their own directory and are in no generation.
    earlier: Tuple[str, ...] = ()
    #: Distinct native_form_ledger.origin values referencing this release (e.g. MOUNTED, OSCAR19, CARLOS).
    origins: Tuple[str, ...] = ()


def references(database: Database) -> Dict[str, Reference]:
    """Every release that a saved record, a release row or an unsaved draft names, by manifest digest."""
    tables = database.tables()
    found: Dict[str, Reference] = {}

    def reference(digest: str, form: str) -> Reference:
        return found.setdefault(digest.lower(), Reference(digest.lower(), form))

    if "native_form_release" in tables:
        for digest, form, release, label in database.rows(
                ["HEX(manifest_sha256)", "form_key", "form_release", "label"], "FROM native_form_release"):
            entry = reference(digest, form)
            entry.release, entry.label = release, label
    if "native_form_draft" in tables:
        for digest, form, count in database.rows(["HEX(manifest_sha256)", "form_key", "COUNT(*)"],
                                                 "FROM native_form_draft GROUP BY manifest_sha256, form_key"):
            reference(digest, form).drafts += int(count)
    if "native_form_ledger" in tables:
        # This engine registers its release with every save and is alone in keeping drafts.
        own = set(found)
        for digest, form, table, origin, count in database.rows(
                ["HEX(manifest_sha256)", "form_key", "native_table", "origin", "COUNT(*)"],
                "FROM native_form_ledger GROUP BY manifest_sha256, form_key, native_table, origin"):
            entry = reference(digest, form)
            entry.records += int(count)
            if origin:
                entry.origins = tuple(sorted({*entry.origins, origin}))
            if entry.digest not in own:
                entry.earlier = tuple(sorted({*entry.earlier, table}))
    return found


def referenced(database: Optional[Database]) -> Optional[Dict[str, Reference]]:
    """`references`, or None when the database cannot be asked."""
    if database is None:
        return None
    try:
        return references(database)
    except Unreachable:
        return None


# --- historical sources ------------------------------------------------------

@dataclass
class Source:
    """A row of native_form_source: where historical records are."""
    key: str
    label: str
    relations: Dict[str, dict]
    write: str
    listed: str
    counts: str
    origin: str
    names: List[str] = field(default_factory=list)
    access: Dict[str, Any] = field(default_factory=dict)
    high_water: Optional[int] = None
    next_id: Optional[int] = None

    def item(self) -> dict:
        """The same facts as an entry of an inventory file."""
        return {"key": self.key, "label": self.label, "origin": self.origin, "names": self.names,
                "relations": self.relations, "counts": self.counts, "access": self.access,
                "listed": self.listed, "write": self.write}


def sources(database: Database) -> Dict[str, Source]:
    if SOURCE_TABLE not in database.tables():
        return {}
    result = {}
    for key, label, names, origin, relations, access, counts, listed, write, high, following in database.rows(
            ["source_key", "label", "form_names", "origin", "relations", "access_policy", "counts", "listed",
             "write_mode", "high_water_id", "next_id"], f"FROM {SOURCE_TABLE} ORDER BY source_key"):
        result[key] = Source(key, label, json.loads(relations), write, listed, counts, origin, json.loads(names),
                             json.loads(access), high, following)
    return result


def engine_records(query, schema: str) -> List[str]:
    """Rows of the form engine, for a command that is about to put another clinic's records here.

    A saved form belongs to a patient number, and in the copied database that
    number is another person. query is the caller's own: SQL in, rows out.
    """
    present = _present(query, schema)
    found = []
    for table in RECORD_TABLES:
        count = int(query(f"SELECT COUNT(*) FROM {quoted(schema)}.{quoted(table)}")[0][0]) if table in present else 0
        if count:
            found.append(f"{table}: {count} row(s), expected 0 (saved CARLOS forms)")
    return found


def import_problems(query, schema: str) -> List[str]:
    """After an import: nothing was saved meanwhile, and every historical source still has its tables."""
    present = _present(query, schema)
    problems = engine_records(query, schema)
    if SOURCE_TABLE in present:
        for key, tables in query("SELECT source_key, IFNULL(JSON_COMPACT(JSON_EXTRACT(relations, '$.*.table')), '[]') FROM "
                                 f"{quoted(schema)}.{SOURCE_TABLE} WHERE listed <> 'suppressed' ORDER BY source_key"):
            missing = sorted(set(json.loads(tables)) - present)
            if missing:
                problems.append(f"historical form source {key} names missing tables: {', '.join(missing)}")
    return problems


def _present(query, schema: str) -> Set[str]:
    return {row[0] for row in query("SELECT TABLE_NAME FROM information_schema.TABLES "
                                    f"WHERE TABLE_SCHEMA = {literal(schema)}")}


def is_reserved(source: Source, tables: Dict[str, str]) -> bool:
    """A migration registers some removed forms before an import may bring their
    table, so that the chart does not list them then. Without the table there is nothing to read."""
    return source.listed == "suppressed" and source.relations["record"]["table"] not in tables


def table_notes(database: Database, known: Iterable[Source], tables: Dict[str, str]) -> List[str]:
    """What an administrator should know about the tables of the historical sources. None of it stops a form."""
    wanted = sorted({(source.relations["record"]["table"], source.relations["record"].get("patient") or "")
                     for source in known if source.relations["record"]["table"] in tables})
    # The chart asks every form table for the patient. A migration gives the tables that it finds an index for
    # that; an import can bring another one later. Some of these tables have a zero date as a default, which the
    # usual mode of a server refuses in any ALTER.
    indexed = database.indexed()
    notes = [f"the form table {table} has no index on {patient}, so every chart opens more slowly. To add one: "
             f"SET STATEMENT sql_mode='ALLOW_INVALID_DATES' FOR ALTER TABLE {quoted(table)} "
             f"ADD INDEX idx_native_form_patient ({quoted(patient)})"
             for table, patient in wanted if patient and (table, patient.lower()) not in indexed]
    return notes + [f"the form table {table} uses the engine MyISAM. Its records can be read, but a crash of the server "
                    f"can damage it. 'carlos-ctl forms convert-engine {table} --to Aria --dry-run' checks a conversion; "
                    "no other command converts a table"
                    for table in sorted({table for table, _ in wanted}) if tables[table].lower() == "myisam"]


def relation_problems(database: Database, source: Source, tables: Dict[str, str]) -> List[str]:
    """Compare the relations of a source with the live schema."""
    problems = []
    for role, relation in source.relations.items():
        table = relation["table"]
        if table not in tables:
            problems.append(f"{source.key}: the table {table} ({role}) does not exist")
            continue
        columns = database.columns(table)
        named = [relation[member] for member in ("id", "patient", "owner", "created", "edited", "author")
                 if member in relation] + list(relation.get("match", {}))
        problems += [f"{source.key}: {table} has no column {column}" for column in named if column not in columns]
        for member in ("id", "patient") if role == "record" else ("owner",):
            name = relation.get(member)
            if name is None:
                problems.append(f"{source.key}: {role} does not name its {member} column")
            elif name in columns and not columns[name]["type"].endswith("int"):
                problems.append(f"{source.key}: {table}.{name} is not an integer column")
        if source.write == "append" and tables[table].lower() != "innodb":
            problems.append(f"{source.key}: {table} uses the engine {tables[table]}, which cannot undo a failed "
                            "save; use write mode frozen or none")
    return problems


def count_records(database: Database, source: Source) -> Tuple[int, int]:
    """Rows of the record relation, and those written after the source was frozen. Never which rows."""
    relation = source.relations["record"]
    late = "0" if source.high_water is None else f"IFNULL(SUM({quoted(relation['id'])} > {source.high_water:d}), 0)"
    conditions = [f"{quoted(column)} = {literal(value)}" for column, value in relation.get("match", {}).items()]
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    total, late = database.rows(["COUNT(*)", late], f"FROM {quoted(relation['table'])}{where}")[0]
    return int(total), int(late)


def _highest_identifier(record: dict) -> str:
    """SQL for the highest identifier that a table ever gave out. AUTO_INCREMENT
    also counts rows that no longer exist."""
    return (f"GREATEST(0, IFNULL((SELECT MAX({quoted(record['id'])}) FROM {quoted(record['table'])}), 0), "
            "IFNULL((SELECT AUTO_INCREMENT - 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() "
            f"AND BINARY TABLE_NAME = BINARY {literal(record['table'])}), 0))")


# --- the site inventory ------------------------------------------------------

@dataclass
class InventoryPlan:
    new: List[Source] = field(default_factory=list)
    changed: List[Tuple[Source, List[str]]] = field(default_factory=list)
    unchanged: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    #: Entries that name a table by another key than the database does, and the key to use.
    renamed: Dict[str, str] = field(default_factory=dict)
    #: Keys that were registered by mistake and used by nothing, and the name of their table that replaces each.
    corrected: Dict[str, str] = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)

    def frozen_now(self, known: Dict[str, Source]) -> List[Source]:
        """Sources whose identifiers this plan fixes for good."""
        return [source for source in [*self.new, *(item for item, _ in self.changed)]
                if source.write == "frozen" and (source.key not in known or known[source.key].write != "frozen")]


def plan_inventory(database: Database, document: dict, province: str,
                   cited: Optional[Collection[str]] = None) -> InventoryPlan:
    """Compare a reviewed inventory with the live schema and the sources already known.
    `cited` are the keys that installed packages name. Without it no key in the database is corrected.

    The rules are those of the application (SourceInventory): nothing is ever
    deleted, a member that the file omits keeps its stored value, registered
    names are added to, the record table of a known source never changes, and a
    frozen source stays frozen.
    """
    tables = database.tables()
    if SOURCE_TABLE not in tables:
        raise FormsError(f"this database has no {SOURCE_TABLE} table; run 'carlos-ctl db-migrate' first")
    known, plan = sources(database), InventoryPlan()
    result, listed = dict(known), set()
    named = {*(cited or ()), *(item["key"] for item in document["sources"])}
    for item in document["sources"]:
        key = item["key"]
        if key in listed:
            plan.problems.append(f"{key} appears twice")
            continue
        listed.add(key)
        if item.get("provinces") and province.upper() not in item["provinces"]:
            plan.skipped.append(key)
            continue
        old = known.get(key)
        mistaken = None if old or cited is None else _mistaken(database, known, item, named)
        if mistaken is not None:
            plan.corrected[mistaken.key] = key
            del result[mistaken.key]
            old = replace(mistaken, key=key)
        new = Source(key=key, label=item["label"], relations=_merged(database, old, item["relations"]),
                     write=item.get("write", old.write if old else "none"),
                     listed=item.get("listed", old.listed if old else "listed"),
                     counts=item.get("counts", old.counts if old else "revisions"),
                     origin=item.get("origin", old.origin if old else "carlos"),
                     names=sorted({*(old.names if old else ()), *item.get("names", ())}),
                     access=item.get("access", old.access if old else {}))
        result[key] = new
        problems = relation_problems(database, new, tables)
        plan.problems.extend(problems)
        if old is None:
            plan.new.append(new)
            continue
        if new.relations["record"]["table"] != old.relations["record"]["table"]:
            plan.problems.append(f"{key} is the history in {old.relations['record']['table']}; "
                                 "a source never moves to another table, use a new key")
        if old.write == "frozen" and new.write != "frozen":
            plan.problems.append(f"{key} is frozen: its records continue in the engine, so it cannot "
                                 f"become '{new.write}' again")
        members = [name for name in ("label", "relations", "write", "listed", "counts", "origin", "access")
                   if getattr(new, name) != getattr(old, name)]
        if mistaken is not None:
            members.insert(0, "key")
        if set(new.names) != set(old.names):
            members.append("names")
        if (old.write == new.write == "frozen" and old.next_id == old.high_water + 1 and not problems
                and int(database.value(_highest_identifier(new.relations["record"]))) > old.high_water):
            members.append("identifiers")  # an import added rows, and nothing was continued yet
        if members:
            plan.changed.append((new, members))
        else:
            plan.unchanged.append(key)
    _check_keys(plan, known, result, listed)
    return plan


def _mistaken(database: Database, known: Dict[str, Source], item: dict, cited: Set[str]) -> Optional[Source]:
    """The registered source with the rows of this entry, if someone gave it another key than the name of
    its table and nothing used that key yet. Packages name an existing table by its own name, so the
    mistake would lock them out for good."""
    record, tables = item["relations"]["record"], database.tables()
    if item["key"] != record["table"] or "match" in record:
        return None
    for source in known.values():
        stored = source.relations["record"]
        if stored["table"] == record["table"] and "match" not in stored and source.key not in cited \
                and not any(int(database.value(f"EXISTS (SELECT 1 FROM {quoted(table)} WHERE {quoted(column)} = "
                                               f"{literal(source.key)})"))
                            for table, column in _KEY_COLUMNS if table in tables):
            return source
    return None


def _merged(database: Database, old: Optional[Source], given: Dict[str, dict]) -> Dict[str, dict]:
    """A given role replaces the stored one. Columns of the records that the file
    leaves out keep their stored name, or come from the table itself."""
    relations = {role: dict(relation) for role, relation in (old.relations if old else {}).items()}
    for role, relation in given.items():
        relation = dict(relation)
        if role == "record":
            stored = relations.get(role, {})
            relation = {**{name: value for name, value in stored.items() if name != "match"}, **relation}
            for name, column in database.columns(relation["table"]).items():
                if column["automatic"]:
                    relation.setdefault("id", name)
                if name.lower() == "demographic_no":
                    relation.setdefault("patient", name)
        relations[role] = relation
    return relations


def _check_keys(plan: InventoryPlan, known: Dict[str, Source], result: Dict[str, Source], listed: set) -> None:
    """Two sources with the same rows would show every record twice, and CARLOS
    refuses the second. The key of an existing table is the one that the database has, and that is its name."""
    tables: Dict[str, List[Source]] = {}
    for _, source in sorted(result.items()):
        tables.setdefault(source.relations["record"]["table"], []).append(source)
    for table, group in tables.items():
        for pair in itertools.combinations(group, 2):
            keys = {source.key for source in pair}
            if not keys & listed or _are_apart(*(source.relations["record"].get("match", {}) for source in pair)):
                continue
            registered = keys & known.keys()
            right = table if table in (registered or keys) or not registered else min(registered)
            for key in sorted(keys - {right}):
                plan.renamed[key] = right
                plan.problems.append(f"{key}: the records in the table {table} "
                                     + (f"are registered as {right}" if registered else "have two entries")
                                     + f"; use the key {right}")


def _are_apart(one: dict, other: dict) -> bool:
    """Whether no row can have the fixed columns of both."""
    return any(str(one[column]) != str(other[column]) for column in one.keys() & other.keys())


def apply_inventory(database: Database, plan: InventoryPlan) -> None:
    """Write the plan in one transaction. A frozen source gets its identifiers here, once."""
    statements = ["START TRANSACTION;",
                  *(f"UPDATE {SOURCE_TABLE} SET source_key = {literal(right)} WHERE source_key = {literal(wrong)};"
                    for wrong, right in plan.corrected.items())]
    for source in [*plan.new, *(item for item, _ in plan.changed)]:
        record = source.relations["record"]
        high = _highest_identifier(record) if source.write == "frozen" else "NULL"
        values = {
            "source_key": literal(source.key), "label": literal(source.label),
            "form_names": literal(json.dumps(source.names, ensure_ascii=False)), "origin": literal(source.origin),
            "relations": literal(json.dumps(source.relations, ensure_ascii=False)),
            "access_policy": literal(json.dumps(source.access, ensure_ascii=False)),
            "counts": literal(source.counts), "listed": literal(source.listed), "write_mode": literal(source.write),
            "high_water_id": "@high", "next_id": "@next", "lastUpdateUser": literal(_UPDATE_USER)}
        statements += [
            "SET @old_high = NULL, @old_next = NULL;",
            f"SELECT high_water_id, next_id INTO @old_high, @old_next FROM {SOURCE_TABLE} "
            f"WHERE source_key = {literal(source.key)} FOR UPDATE;",
            f"SET @high = {high};",
            # Identifiers that were given out for continued records never change again.
            "SET @keep = @old_next IS NOT NULL AND NOT (@old_next = @old_high + 1 AND @high > @old_high);",
            "SET @next = IF(@keep, @old_next, @high + 1);",
            "SET @high = IF(@keep, @old_high, @high);",
            f"INSERT INTO {SOURCE_TABLE} ({', '.join(values)}) VALUES ({', '.join(values.values())}) "
            "ON DUPLICATE KEY UPDATE " + ", ".join(f"{name} = VALUES({name})" for name in values
                                                   if name != "source_key") + ";",
        ]
    statements.append("COMMIT;")
    database.execute("\n".join(statements))

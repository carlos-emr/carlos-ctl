# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Strict JSON and the native form schemas that the installed carlos-emr ships.

The schemas are the contract between a form package, the application and this
tool. They are read from the deployed web application, so a new carlos-emr can
extend them without a new carlos-ctl. Only the JSON Schema keywords those files
use are interpreted. Any other keyword stops the check: a rule that is not
understood must never count as a rule that passed.
"""

import json
import os
import re
import unicodedata
from typing import Any, Dict, Iterator, Optional

from . import util

SPECIFICATION = ("WEB-INF", "classes", "native-forms", "spec", "v1")
#: Deeper than any policy, inventory or manifest, and far from Python's recursion limit.
MAX_DEPTH = 64
#: Keywords that say nothing about whether a document is valid.
_ANNOTATIONS = frozenset({"$schema", "$id", "$comment", "$defs", "title", "description"})
_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


class FormsError(Exception):
    """A refusal that an operator can act on. It never contains clinical data."""


def read(path: str, limit: int) -> bytes:
    """A file that the operator named."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(limit + 1)
    except OSError as exc:
        raise FormsError(f"cannot read {path}: {exc.strerror}") from None
    if len(data) > limit:
        raise FormsError(f"{path} is larger than {limit >> 20} MiB")
    return data


def parse(data: bytes, name: str) -> Any:
    """Strict JSON: UTF-8, no duplicate keys, no NaN, no trailing text."""

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("an object repeats a key")
        return result

    def refuse_constant(text):
        raise ValueError(f"{text} is not JSON")

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=refuse_constant)
        _check_depth(value)
    except UnicodeDecodeError:
        raise FormsError(f"{name} is not valid UTF-8") from None
    except RecursionError:
        raise FormsError(f"{name} is nested too deeply") from None
    except ValueError as exc:
        # json reports a position and the rule, never the text around it
        raise FormsError(f"{name} is not valid JSON: {exc}") from None
    return value


def _check_depth(value: Any) -> None:
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise ValueError("nested too deeply")
        children = item.values() if isinstance(item, dict) else item if isinstance(item, list) else ()
        pending.extend((child, depth + 1) for child in children)


def dump(value: Any) -> bytes:
    """Readable and stable: the same content always gives the same bytes."""
    return (json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def printable(text: str) -> str:
    """Text of a package for the terminal. No control or formatting character
    in a title can hide a line of the plan that an operator confirms, or add one."""
    return "".join(ch if ch.isprintable() or unicodedata.category(ch) == "Zs" else "\ufffd" for ch in text)


class Schemas:
    """The specification v1 of one deployed web application."""

    def __init__(self, directory: Optional[str] = None):
        self.directory = directory or os.path.join(util.WEBAPP, *SPECIFICATION)
        self._documents: Dict[str, Any] = {}

    def available(self) -> bool:
        return os.path.isfile(os.path.join(self.directory, "policy.schema.json"))

    def check(self, value: Any, schema: str, name: str, definition: Optional[str] = None) -> None:
        """Refuse `value` with the place and the rule of its first fault.

        `definition` names one of the schema's `$defs` instead of the whole document."""
        document = self._load(schema + ".schema.json")
        rules = document if definition is None else document["$defs"][definition]
        for pointer, rule in self._faults(value, rules, document, ""):
            raise FormsError(f"{name}: {pointer or '/'} {rule}")

    def _load(self, file: str) -> Any:
        if file not in self._documents:
            path = os.path.join(self.directory, file)
            try:
                with open(path, "rb") as fh:
                    self._documents[file] = parse(fh.read(), file)
            except OSError as exc:
                raise FormsError(f"the installed carlos-emr has no readable form specification "
                                 f"({path}: {exc.strerror}); install a carlos-emr with the native "
                                 "form engine") from None
        return self._documents[file]

    def _resolve(self, reference: str, document: Any):
        file, _, path = reference.partition("#")
        if file:
            document = self._load(file)
        target = document
        for key in filter(None, path.split("/")):
            target = target[key]
        return target, document

    def _faults(self, value: Any, rules: Any, document: Any, at: str) -> Iterator[tuple]:
        for keyword, rule in rules.items():
            if keyword in _ANNOTATIONS:
                continue
            check = getattr(self, "_" + keyword.lstrip("$"), None)
            if check is None:
                raise FormsError(f"the form specification of the installed carlos-emr uses the rule "
                                 f"'{keyword}', which this carlos-ctl does not know; upgrade carlos-ctl")
            yield from check(value, rule, rules, document, at)

    # One method for each JSON Schema keyword, named after it. -----------------

    def _ref(self, value, rule, rules, document, at):
        target, owner = self._resolve(rule, document)
        yield from self._faults(value, target, owner, at)

    def _type(self, value, rule, rules, document, at):
        names = rule if isinstance(rule, list) else [rule]
        if not any(_TYPES[name](value) for name in names):
            yield at, "must be of type " + " or ".join(names)

    def _const(self, value, rule, rules, document, at):
        if type(value) is not type(rule) or value != rule:
            yield at, f"must be {json.dumps(rule)}"

    def _enum(self, value, rule, rules, document, at):
        if not any(type(value) is type(item) and value == item for item in rule):
            yield at, "must be one of " + ", ".join(json.dumps(item) for item in rule)

    def _not(self, value, rule, rules, document, at):
        if not any(self._faults(value, rule, document, at)):
            yield at, f"must not match {json.dumps(rule)}"

    def _pattern(self, value, rule, rules, document, at):
        if isinstance(value, str) and not matches(rule, value):
            yield at, f"does not match {rule}"

    def _minLength(self, value, rule, rules, document, at):
        if isinstance(value, str) and len(value) < rule:
            yield at, f"is shorter than {rule} characters"

    def _maxLength(self, value, rule, rules, document, at):
        if isinstance(value, str) and len(value) > rule:
            yield at, f"is longer than {rule} characters"

    def _required(self, value, rule, rules, document, at):
        if isinstance(value, dict):
            for key in rule:
                if key not in value:
                    yield at, f"lacks '{key}'"

    def _properties(self, value, rule, rules, document, at):
        if isinstance(value, dict):
            for key, child in rule.items():
                if key in value:
                    yield from self._faults(value[key], child, document, f"{at}/{key}")

    def _additionalProperties(self, value, rule, rules, document, at):
        if not isinstance(value, dict):
            return
        for key in value.keys() - rules.get("properties", {}).keys():
            if rule is False:
                yield at, f"has the unknown member {json.dumps(key)[:80]}"
            elif rule is not True:
                yield from self._faults(value[key], rule, document, f"{at}/{key}")

    def _propertyNames(self, value, rule, rules, document, at):
        if isinstance(value, dict):
            for key in value:
                yield from self._faults(key, rule, document, f"{at} member {json.dumps(key)[:80]}")

    def _minProperties(self, value, rule, rules, document, at):
        if isinstance(value, dict) and len(value) < rule:
            yield at, f"has fewer than {rule} members"

    def _maxProperties(self, value, rule, rules, document, at):
        if isinstance(value, dict) and len(value) > rule:
            yield at, f"has more than {rule} members"

    def _items(self, value, rule, rules, document, at):
        if isinstance(value, list):
            for index, item in enumerate(value):
                yield from self._faults(item, rule, document, f"{at}/{index}")

    def _minItems(self, value, rule, rules, document, at):
        if isinstance(value, list) and len(value) < rule:
            yield at, f"has fewer than {rule} entries"

    def _maxItems(self, value, rule, rules, document, at):
        if isinstance(value, list) and len(value) > rule:
            yield at, f"has more than {rule} entries"

    def _uniqueItems(self, value, rule, rules, document, at):
        if rule and isinstance(value, list):
            seen = [json.dumps(item, sort_keys=True) for item in value]
            if len(set(seen)) != len(seen):
                yield at, "repeats an entry"


def matches(pattern: str, value: str) -> bool:
    """JSON Schema search semantics. Python's `$` also matches before a final
    newline, which the ECMAScript of the specification does not allow."""
    if pattern.endswith("$") and not pattern.endswith(r"\$"):
        pattern = pattern[:-1] + r"\Z"
    return re.search(pattern, value, flags=re.ASCII) is not None

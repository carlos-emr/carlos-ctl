# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""`carlos-ctl forms`: install, check, remove and roll back native form packages.

A form package is data. It is copied, checked and given to CARLOS, and it never
decides anything here: not its trust, not its access to historical records and
not a table name. Those are decisions of the operator, shown before they are
made and written to the policy of the new generation.
"""

import argparse
import contextlib
import json
import os
import re
import shlex
import tempfile
from typing import Callable, Collection, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from . import (
    config, dbops, formsdb, formsgrants, formsjson, formspackage, formsplan, formsroot, formsverifier, provision, util,
)
from .formsjson import FormsError, Schemas, matches, parse
from .formspackage import Package
from .formsplan import Installed, Plan, Site
from .util import die, log, need_root, warn

#: Exit status. 1: refused, or a problem was found. 2: wrong use, or not confirmed. 3: not everything could be checked.
PROBLEM, NOT_CONFIRMED, INCOMPLETE = 1, 2, 3
_MAX_INVENTORY = 4 << 20


# --- what is there -------------------------------------------------------------

def _database() -> Optional[formsdb.Database]:
    return formsdb.Database() if dbops.db_root_ok() else None


def _site(installed: Installed, database: Optional[formsdb.Database]) -> Site:
    references = formsdb.referenced(database)
    sources = {item["key"]: item for item in installed.inventory["sources"]}
    if database is not None and references is not None:
        for key, source in formsdb.sources(database).items():
            sources[key] = {**sources.get(key, {}), **source.item()}
    if references is None:
        warn("the database did not answer. Every installed release stays, because saved records may need it.")
    return Site(references, sources, config.load().schema_province)


@contextlib.contextmanager
def _opened(paths: Sequence[str], schemas: Schemas) -> Iterator[List[Package]]:
    """Check package directories and archives. Archives are unpacked into a private directory."""
    with tempfile.TemporaryDirectory(prefix="carlos-forms-", dir="/var/tmp") as private:
        packages = []
        for number, path in enumerate(paths):
            path = path.rstrip("/") or "/"
            if not formspackage.is_archive(path) or os.path.isdir(path):
                packages.append(formspackage.load(path, schemas))
                continue
            target = os.path.join(private, str(number))
            os.mkdir(target, 0o700)
            try:
                packages.append(formspackage.load(formspackage.unpack(path, target), schemas))
            except FormsError as exc:
                raise FormsError(str(exc).replace(target, path)) from None
        yield packages


# --- the application's check ---------------------------------------------------

def _refused_releases(items: Collection[dict], verdict: formsverifier.Verdict,
                      references: Optional[Dict[str, formsdb.Reference]],
                      directory: Optional[str] = None) -> Tuple[List[str], List[str], Set[str]]:
    """What to do about installed releases that this version of CARLOS refuses, usually since it was updated.

    Returns a text for each form whose saved records nothing opens, a text for each other form that has to be
    replaced, and the earlier releases whose refusal does no harm. `directory` is the generation, if it stays.
    """
    closed = formsplan.closed_records(items, verdict.refused, references)
    lost, idle, harmless = [], [], set()
    active = {item["id"]: item for item in items if item["state"] == "active"}
    for form, digests in closed.items():
        names = {item["manifest"]: item["release"] for item in items if item["id"] == form}
        releases = " and ".join(names.get(digest) or f"sha256 {digest[:12]}" for digest in digests)
        path, new = "PACKAGE", active.get(form)
        if new is not None and new["manifest"] not in verdict.refused:
            what = f"Release {new['release']} is active and does not open them. If it was reviewed for them"
            if directory:
                path = shlex.quote(os.path.join(directory, new["path"]))
        else:
            what = "With a release that this CARLOS accepts and that was reviewed for them"
        lost.append(
            (f"saved records need {form} {releases}, which this CARLOS refuses" if references is not None else
             f"this CARLOS refuses {form} {releases}, and the database did not answer whether saved records need it")
            + ". Such records are unchanged in the database, but cannot be opened until a release that opens them is "
            f"installed. {what}: sudo carlos-ctl forms install {path} "
            + " ".join(f"--opens {digest}" for digest in digests))
    needed = {digest for digests in closed.values() for digest in digests}
    for item in items:
        if item["manifest"] not in verdict.refused or item["state"] == "revoked" or item["manifest"] in needed:
            continue
        if item["state"] == "history":
            harmless.add(item["manifest"])
        elif item["id"] not in closed:
            idle.append(f"this CARLOS refuses {item['id']} {item['release']}, so nobody can use the form"
                        + (" or open the records of its historical sources with it" if item.get("sources") else "")
                        + ". No saved record needs exactly this release. Install one that this CARLOS accepts: "
                        "sudo carlos-ctl forms install PACKAGE")
    return lost, idle, harmless


def _judge(directory: str, plan: Plan, installed: Installed, root: formsroot.Root,
           references: Optional[Dict[str, formsdb.Reference]], lenient: bool = False, stays: bool = True) -> List[str]:
    """Refuse a generation that CARLOS would not use, or in which this change breaks a form.

    A form that CARLOS already refuses in the generation in use does not stop a
    change to another one, nor does one that this change stops with a warning.
    `lenient` is for a rollback, the way out of a bad state: only a generation
    that is unusable as a whole stops it. Returns what the administrator has to
    know about installed releases that CARLOS refuses.
    """
    try:
        verdict = formsverifier.verify(directory)
    except formsverifier.VerifierUnavailable as exc:
        if not lenient:
            raise
        warn(f"{exc}. Going back without this check.")
        return []
    if verdict.problems:
        raise FormsError("CARLOS refuses this generation:\n" + "\n".join(f"  {text}" for text in verdict.problems))
    bad = [item for digest, item in plan.items.items()
           if item["state"] != "revoked" and verdict.state(digest) != formsverifier.GOOD]
    if not bad:
        return []
    lost, idle, harmless = _refused_releases(list(plan.items.values()), verdict, references,
                                             directory if stays else None)
    known = {digest: item for digest, item in installed.items.items() if item["state"] != "revoked"}
    earlier = formsverifier.Verdict()
    if not lenient and any(item["manifest"] in known for item in bad):
        earlier = formsverifier.verify(root.generation(installed.name))
    refused = []
    for item in bad:
        digest, text = item["manifest"], f"  {item['id']} {item['release']}: {verdict.explain(item['manifest'])}"
        stopped = digest in plan.stopped and verdict.state(digest) == formsverifier.MISMATCH
        if not lenient and not stopped and (digest not in known or earlier.state(digest) == formsverifier.GOOD):
            refused.append(text)
        elif digest not in harmless:
            warn(f"CARLOS cannot use{text[1:]}")
    if refused:
        raise FormsError("CARLOS refuses:\n" + "\n".join(refused))
    return idle + lost


def _check_again(root: formsroot.Root, installed: Installed, references: Optional[Dict[str, formsdb.Reference]],
                 packages: Collection[Package]) -> int:
    """Nothing has to be installed. CARLOS may have been updated since, and may refuse what is installed now."""
    try:
        verdict = formsverifier.verify(root.generation(installed.name))
    except formsverifier.VerifierUnavailable as exc:
        warn(f"not checked: {exc}")
        return INCOMPLETE
    items = list(installed.items.values())
    lost, idle, harmless = _refused_releases(items, verdict, references, root.generation(installed.name))
    bad = {item["manifest"] for item in items if item["state"] != "revoked" and item["manifest"] not in harmless
           and verdict.state(item["manifest"]) != formsverifier.GOOD}
    for item in items:
        if item["manifest"] in bad:
            warn(f"CARLOS cannot use {item['id']} {item['release']}: {verdict.explain(item['manifest'])}")
    for text in verdict.problems + idle + lost:
        warn(text)
    return PROBLEM if verdict.problems or bad & {package.digest for package in packages} else 0


# --- making a change -----------------------------------------------------------

def _pairs(plan: Plan, root: formsroot.Root) -> List[Tuple[dict, Package]]:
    """An intact copy of every package of the plan."""
    pairs = []
    for digest, item in plan.items.items():
        package = plan.packages.get(digest)
        if package is None:
            found = root.find(digest)
            if found is None:
                raise FormsError(f"the installed copy of {item['id']} {item['release']} is damaged or missing and no "
                                 f"other generation has it (sha256 {digest}). Install the same package again, with "
                                 "--history if it is not the active release, or restore it from the backup.")
            package = found[1]
            plan.say("repair", f"{item['id']} {item['release']}", "from another generation")
        pairs.append((item, package))
    return pairs


def _confirmed(options) -> bool:
    if options.yes:
        return True
    if not provision._interactive():
        warn("nothing was changed: this is not a terminal, so nobody can confirm. Add --yes after reviewing the plan.")
        return False
    if provision._confirm("make this change?"):
        return True
    log("nothing was changed")
    return False


def _show(plan: Plan, installed: Installed) -> None:
    log(f"generation in use: {installed.name or 'none'}")
    for line in plan.lines:
        print(line)
    for text in plan.unchecked:
        warn(f"not checked: {text}")
    kept = sum(item["state"] == "history" for item in plan.items.values())
    if kept:
        print(f"  {kept} earlier release{'s stay' if kept > 1 else ' stays'} installed for saved records")
    for text in plan.notes:
        log(f"note: {text}")
    for text in plan.warnings:
        warn(text)


def _carry_out(root: formsroot.Root, installed: Installed, plan: Plan, action: str, options,
               references: Optional[Dict[str, formsdb.Reference]], between=lambda: None) -> int:
    """Show, confirm, write, check, and only then use the new generation.

    `between` runs after the new generation was accepted and before it is used.
    """
    pairs = _pairs(plan, root)
    _show(plan, installed)
    if not plan.changed:
        log("nothing to change")
        return 0
    lenient = action == "rollback"
    if options.dry_run:
        with formsroot.candidate(pairs, plan.inventory, root.schemas) as directory:
            advice = _judge(directory, plan, installed, root, references, lenient, stays=False)
        for text in advice:
            warn(text)
        if plan.unchecked:
            log("dry run: nothing was changed, and not everything was checked")
            return INCOMPLETE
        log("dry run: the change passed every check and nothing was changed")
        return 0
    if not _confirmed(options):
        return NOT_CONFIRMED
    name = root.create(pairs, plan.inventory)
    try:
        advice = _judge(root.generation(name), plan, installed, root, references, lenient)
        between()
    except BaseException:
        with contextlib.suppress(FormsError):  # an unused generation does no harm, and prune removes it
            root.delete(name)
        raise
    root.use(name, action, plan.content)
    _done(name, advice)
    return 0


def _done(name: str, advice: Sequence[str]) -> None:
    log(f"generation {name} is in use. CARLOS notices it within a few seconds; no restart is needed.")
    log("'carlos-ctl forms rollback' goes back.")
    # Last, so that it stays on the screen.
    for text in advice:
        warn(text)


@contextlib.contextmanager
def _change(options) -> Iterator[formsroot.Root]:
    """The installed root, locked unless nothing will be written."""
    root = formsroot.Root()
    if options.dry_run:
        yield root
    else:
        with root.locked():
            yield root


# --- commands ------------------------------------------------------------------

def _install(options) -> int:
    with _change(options) as root, _opened(options.package, root.schemas) as packages:
        installed = Installed.load(root)
        files, reviewed = _reviewed(options.grants, packages, root.schemas)
        database = _database()
        site = _site(installed, database)
        misfits = formsplan.misfits(packages, site) if options.fitting else []
        if misfits:
            if site.references is None:
                raise FormsError("--fitting compares the packages with the database, and MariaDB did not answer")
            left_out = {package.digest for package, _ in misfits}
            packages = [package for package in packages if package.digest not in left_out]
            log(f"left out, because they do not fit this site: {len(misfits)}")
            for package, reason in misfits:
                print(f"  {package.id} {package.release}: {reason}")
            if not packages:
                raise FormsError("no package of this command fits this site")
        for file in files:
            log(file.heading(packages))
        request = formsplan.Request(
            packages, {grant.member: set(getattr(options, grant.member)) for grant in formsplan.GRANTS},
            opens=tuple(options.opens), print_corrections=tuple(options.print_correction), required=options.required,
            history=options.history, unrevoke=options.unrevoke, reviewed=reviewed)
        plan = formsplan.install(installed, request, site)
        _compare_inventory(plan, database, site)
        status = _carry_out(root, installed, plan, "install", options, site.references)
        return status if plan.changed else _check_again(root, installed, site.references, packages)


def _reviewed(paths: Sequence[str], packages: Sequence[Package],
              schemas: Schemas) -> Tuple[List[formsgrants.GrantsFile], Dict[str, dict]]:
    """The files of --grants, and what they give to each package. The plan or check shows every single line of it."""
    files = [formsgrants.read(path, schemas) for path in paths]
    return files, formsgrants.match(files, packages)


def _compare_inventory(plan: Plan, database: Optional[formsdb.Database], site: Site) -> None:
    """Refuse a generation whose inventory CARLOS would refuse. The form of such
    a source would answer with an error as soon as a clinician opens it."""
    if database is None or site.references is None:
        plan.unchecked.append("whether the historical sources match the database, because it did not answer")
    elif plan.inventory["sources"]:
        problems = formsdb.plan_inventory(database, plan.inventory, site.province).problems
        if problems:
            raise FormsError("the historical sources of this site do not match the database:\n"
                             + "\n".join(f"  {text}" for text in problems)
                             + "\nCorrect them with 'carlos-ctl forms inventory apply FILE'. A package that names "
                             "another key needs a corrected release.")
    if database is not None and site.references is not None:
        plan.notes += formsdb.table_notes(database, formsdb.sources(database).values(), database.tables())


def _remove(options) -> int:
    with _change(options) as root:
        installed = Installed.load(root)
        site = _site(installed, _database())
        plan = formsplan.remove(installed, options.id, site, release=options.release,
                                revoke=options.revoke, allow_required=options.allow_required)
        return _carry_out(root, installed, plan, "revoke" if options.revoke else "remove", options, site.references)


def _rollback(options) -> int:
    with _change(options) as root:
        current, installed = None, Installed()
        try:
            current = root.current()
            installed = Installed.load(root)
        except FormsError as exc:
            warn(f"the generation in use cannot be read: {exc}")
        target_name = options.generation or (current and root.before(current))
        if not target_name:
            raise FormsError("there is no earlier generation to go back to; name one of "
                             "'carlos-ctl forms list-generations'")
        if target_name == current:
            raise FormsError(f"generation {target_name} is already in use")
        if target_name not in root.names():
            raise FormsError(f"there is no generation {target_name}; see 'carlos-ctl forms list-generations'")
        target = Installed.load(root, target_name)
        site = _site(installed, _database())
        plan = formsplan.rollback(installed, target, site, root.find)
        if plan.changed or target.damaged:
            plan.changed = True
            return _carry_out(root, installed, plan, "rollback", options, site.references)
        # Nothing has to come along: the earlier generation is used as it is.
        _show(plan, installed)
        advice = _judge(root.generation(target_name), plan, installed, root, site.references, lenient=True)
        if options.dry_run:
            for text in advice:
                warn(text)
            log("dry run: nothing was changed")
            return 0
        if not _confirmed(options):
            return NOT_CONFIRMED
        root.use(target_name, "rollback")
        _done(target_name, advice)
        return 0


def _verify(options) -> int:
    root = formsroot.Root()
    with _opened(options.package, root.schemas) as packages:
        formsplan.refuse_repeats(packages)
        files, reviewed = _reviewed(options.grants, packages, root.schemas)
        for file in files:
            log(file.heading(packages))
        inventory, items = _in_use(root)
        database = _database()
        stored = formsdb.sources(database) if database is not None else {}
        inventory = formsplan.with_write_modes(inventory, {key: source.write for key, source in stored.items()})
        known = {**{key: source.item() for key, source in stored.items()},
                 **{item["key"]: item for item in inventory["sources"]}}
        wanted = sorted({key for package in packages for key in package.sources})
        unknown = [key for key in wanted if key not in known]
        lacks = "which this site does not know"
        if database is None:
            lacks = "not checked, because the database did not answer"
        # A package is judged by itself. That this site lacks a source is said beside the source.
        inventory = {**inventory, "sources": [known.get(key) or {
            "key": key, "label": key, "relations": {"record": {"table": "unknown"}}} for key in wanted]}
        pairs = [({"id": package.id, "release": package.release, "manifest": package.digest, "path": package.directory,
                   "state": "active", "operations": list(package.operations),
                   **{grant.member: list(getattr(package, grant.member)) for grant in formsplan.GRANTS}}, package)
                 for package in packages]
        with formsroot.candidate(pairs, inventory, root.schemas) as directory:
            verdict = formsverifier.verify(directory)
        for text in verdict.problems:
            warn(text)
        good = not verdict.problems
        for package in packages:
            # Only a package without a fault of its own gets as far as the comparison with a source.
            misfit = verdict.state(package.digest) == formsverifier.MISMATCH
            good = good and (misfit or verdict.state(package.digest) == formsverifier.GOOD)
            print(f"{package.id} {package.release}  {formsverifier.GOOD if misfit else verdict.explain(package.digest)}")
            print(f"  sha256 {package.digest}")
            print(f"  {package.summary()}")
            if misfit and package.stores_in not in unknown:
                print(f"  does not fit this site yet: {verdict.packages[package.digest][1]}")
            for grant in formsplan.GRANTS:
                here = None if items is None else formsplan.granted(items, package, grant.member)
                file = reviewed.get(package.digest, {}).get(grant.member, ()) if options.grants else None
                for value in getattr(package, grant.member):
                    good = good and (file is None or value in file)
                    remark = (f", {lacks}" if grant.member == "sources" and value in unknown else
                              "" if file is not None and value in file else
                              ", which --grants does not give" if file is not None else
                              f", not granted here yet ({grant.argument(value)})"
                              if here is not None and value not in here else "")
                    print(f"  asks for the {grant.name} {value}{remark}")
            for value in package.operations:
                print(f"  uses the operation {value}")
        for text in _installed_too(root, items, {package.id for package in packages}, database):
            warn(text)
        return 0 if good else PROBLEM


def _installed_too(root: formsroot.Root, items: Optional[List[dict]], forms: Set[str],
                   database: Optional[formsdb.Database]) -> List[str]:
    """What these forms need that are installed already and that this version of CARLOS refuses."""
    if not any(item["id"] in forms and item["state"] != "revoked" for item in items or ()):
        return []
    lost, idle, _ = _refused_releases([item for item in items if item["id"] in forms],
                                      formsverifier.verify(root.generation(root.current())),
                                      formsdb.referenced(database))
    return idle + lost


def _in_use(root: formsroot.Root) -> Tuple[dict, Optional[List[dict]]]:
    """Inventory and policy of this site, if this user can read them. A package can be checked without them."""
    try:
        name = root.current()
        return root.inventory(name), root.policy(name) if name else []
    except FormsError as exc:
        warn(f"checking without the inventory and the permissions of this site: {exc}")
        return formsroot.EMPTY_INVENTORY, None


def _list_generations(options) -> int:
    root = formsroot.Root()
    current, made = root.current(), {change.after: change for change in root.changes() if change.action != "rollback"
                                     or change.content != change.after}
    generations = []
    for name in reversed(root.names()):
        entry = {"generation": name, "current": name == current, "made": made[name].when if name in made else None,
                 "by": made[name].action if name in made else None}
        try:
            entry.update(formsroot.summary(root.policy(name)))
        except FormsError as exc:
            entry["problem"] = str(exc)
        generations.append(entry)
    if options.json:
        print(json.dumps({"format": 1, "generations": generations}, indent=1))
        return 0
    if not generations:
        log("no form was ever installed")
    for entry in generations:
        what = entry.get("problem") or (f"{entry['active']} active, {entry['history']} for saved records"
                                        + (f", {entry['revoked']} revoked" if entry["revoked"] else ""))
        print(f"{'*' if entry['current'] else ' '} {entry['generation']}  {entry['by'] or 'never used':<10}  {what}")
    return 0


def _prune(options) -> int:
    with _change(options) as root:
        names, current = root.names(), root.current()
        if current is None:
            raise FormsError("no generation is in use, so none is deleted")
        references = formsdb.referenced(_database())
        if references is None:
            warn("the database did not answer. Every generation with a release that is nowhere else stays.")
        keep = set(names[-options.keep:]) | {current}
        intact = {name: _intact(root, name) for name in names}
        safe = set().union(*(intact[name] for name in keep & intact.keys()))
        doomed = []
        for name in reversed(names):
            if name in keep:
                continue
            only_here = intact[name] - safe
            if references is not None:
                only_here &= references.keys()
            if only_here:
                safe |= intact[name]
                print(f"  keep    {name}  the only copy of {len(only_here)} release"
                      f"{'s' if len(only_here) > 1 else ''} that saved records may need")
            else:
                doomed.append(name)
        for name in doomed:
            print(f"  delete  {name}")
        if not doomed:
            log("no generation to delete")
            return 0
        if options.dry_run:
            log("dry run: nothing was deleted")
            return 0
        if not _confirmed(options):
            return NOT_CONFIRMED
        for name in doomed:
            root.delete(name)
        log(f"deleted {len(doomed)} generation{'s' if len(doomed) > 1 else ''}")
        return 0


def _intact(root: formsroot.Root, name: str) -> set:
    """Manifests of the undamaged packages of a generation. An unreadable generation has none."""
    try:
        return set(Installed.load(root, name).packages)
    except FormsError:
        return set()


# --- inventory -----------------------------------------------------------------

def _read_inventory(path: str, schemas: Schemas) -> dict:
    document = parse(formsjson.read(path, _MAX_INVENTORY), path)
    schemas.check(document, "inventory", path)
    return document


def merged_inventory(old: dict, new: dict, wrong: Collection[str] = ()) -> dict:
    """The installed inventory with the entries of a file. Only entries with a `wrong` key disappear from it."""
    items = {item["key"]: item for item in old["sources"] if item["key"] not in wrong}
    for item in new["sources"]:
        known = items.get(item["key"], {})
        items[item["key"]] = {**known, **item}
        if known.get("names") or item.get("names"):
            items[item["key"]]["names"] = sorted({*known.get("names", ()), *item.get("names", ())})
    return {"format": 1, "sources": [items[key] for key in sorted(items)]}


def _writers(installed: Installed, key: str) -> List[Package]:
    """Active forms that add rows to this source."""
    return [package for digest, package in installed.packages.items() if installed.items[digest]["state"] == "active"
            and package.stores_in == key and package.backend == "mapped"]


def _apply_inventory(options) -> int:
    with dbops.database_write("forms inventory apply"), _change(options) as root:
        document = _read_inventory(options.file, root.schemas)
        database = _database()
        if database is None:
            raise FormsError("an inventory is checked against the live database, and MariaDB did not answer")
        installed, province = Installed.load(root), config.load().schema_province
        cited = {key for item in installed.items.values() for key in item.get("sources", ())}
        cited |= {key for package in installed.packages.values() for key in package.sources}
        known, change = formsdb.sources(database), formsdb.plan_inventory(database, document, province, cited)
        if change.problems:
            raise FormsError("the inventory does not match this database:\n"
                             + "\n".join(f"  {text}" for text in change.problems))
        plan = formsplan.start(installed)
        for source in change.new:
            total, _ = formsdb.count_records(database, source)
            plan.say("new", f"{source.key}  \"{source.label}\"",
                     f"table {source.relations['record']['table']}, {total} rows, write mode {source.write}")
        for source, members in change.changed:
            plan.say("change", f"{source.key}  \"{source.label}\"", "changes " + ", ".join(members),
                     f"write mode {source.write}")
        if change.unchanged:
            plan.say("unchanged", ", ".join(change.unchanged))
        if change.skipped:
            plan.say("skip", ", ".join(change.skipped), f"not for {province.upper()}")
        for source in change.frozen_now(known):
            plan.warnings.append(f"{source.key} becomes frozen for good: nothing is written to "
                                 f"{source.relations['record']['table']} again, later revisions go to CARLOS")
            writers = _writers(installed, source.key)
            plan.stopped |= {package.digest for package in writers}
            plan.warnings += [f"{package.id} keeps its records there and stops working until a release that "
                              "continues the source is installed" for package in writers]
        plan.notes += formsdb.table_notes(database, [*known.values(), *change.new], database.tables())
        wrong = {key: right for key, right in
                 formsdb.plan_inventory(database, installed.inventory, province).renamed.items() if key not in known}
        for key, right in wrong.items():
            plan.say("drop", key, f"the database has these records as {right}")
        for key, right in change.corrected.items():
            plan.say("correct", right, f"was registered as {key}, and nothing uses that key")
        inventory = formsplan.with_write_modes(
            merged_inventory(installed.inventory, document, {*wrong, *change.corrected}),
            {source.key: source.write for source in [*known.values(), *change.new, *(item for item, _ in change.changed)]})
        writes = bool(change.new or change.changed)
        plan.changed = writes or inventory != installed.inventory
        plan.inventory = inventory

        def register() -> None:
            if writes:
                formsdb.apply_inventory(database, change)
                log(f"registered {len(change.new) + len(change.changed)} sources")

        return _carry_out(root, installed, plan, "inventory", options, formsdb.referenced(database), between=register)


def _convert_engine(options) -> int:
    from . import formsengine
    return formsengine.convert(options)


# --- status --------------------------------------------------------------------

def report(root: formsroot.Root, database: Optional[formsdb.Database], quick: bool = False) -> dict:
    """Everything a monitor or an administrator needs, with counts and names only."""
    problems: List[str] = []
    unknown: List[str] = []
    result = {"format": 1, "root": root.path, "generation": None, "packages": [], "missing": [], "earlier": [],
              "sources": [], "records": {}, "problems": problems, "unknown": unknown, "notes": []}
    installed = Installed()
    try:
        result["generation"] = root.current()
        if result["generation"]:
            installed = Installed.load(root)
            problems += [f"{place} can be changed or cannot be read by the wrong user"
                         for place in root.unprotected(installed.name)[:10]]
    except (FormsError, OSError) as exc:
        problems.append(str(exc))
    references = formsdb.referenced(database)
    if references is None:
        unknown.append("the database did not answer, so saved records and historical sources were not checked")
    verdict = _application(root, installed, quick, problems, unknown)
    lost, idle, harmless = ([], [], set()) if verdict is None else _refused_releases(
        list(installed.items.values()), verdict, references, root.generation(installed.name))
    for digest, item in sorted(installed.items.items(), key=lambda pair: (pair[1]["id"], pair[1]["state"])):
        entry = {"id": item["id"], "release": item["release"], "manifest": digest, "state": item["state"],
                 "required": bool(item.get("required")), "health": "ok", "detail": ""}
        if item.get("printCorrections"):
            entry["printCorrections"] = item["printCorrections"]
        if digest in installed.damaged:
            entry.update(health="DAMAGED", detail=installed.damaged[digest])
        elif item["state"] != "revoked" and verdict is not None and verdict.state(digest) != formsverifier.GOOD:
            entry.update(health=verdict.state(digest), detail=verdict.explain(digest))
        if references is not None:
            entry["records"] = references[digest].records if digest in references else 0
        if digest in harmless:
            result["notes"].append(f"this CARLOS refuses {item['id']} {item['release']}, which was kept for saved "
                                   "records. None needs it now: there is none, or another release opens it")
        elif entry["health"] != "ok":
            problems.append(f"{item['id']} {item['release']}: {entry['detail']}")
        result["packages"].append(entry)
    problems += lost
    result["notes"] += idle
    if database is not None and references is not None:
        try:
            _report_records(result, installed, references, _site(installed, database).sources)
            _report_sources(result, installed, database, quick)
        except formsdb.Unreachable as exc:
            unknown.append(str(exc))
    return result


def _application(root, installed, quick, problems, unknown) -> Optional[formsverifier.Verdict]:
    if quick or not installed.name:
        return None
    try:
        verdict = formsverifier.verify(root.generation(installed.name))
    except formsverifier.VerifierUnavailable as exc:
        unknown.append(str(exc))
        return None
    problems += verdict.problems
    return verdict


def _report_records(result: dict, installed: Installed, references: Dict[str, formsdb.Reference],
                    sources: Dict[str, dict]) -> None:
    openable, revoked = installed.openable(), {digest for digest, item in installed.items.items()
                                               if item["state"] == "revoked"}
    for digest, entry in sorted(references.items(), key=lambda pair: (pair[1].form, pair[0])):
        if entry.records:
            result["records"][entry.form] = result["records"].get(entry.form, 0) + entry.records
        if digest in openable or digest in revoked or entry.earlier:
            continue
        result["missing"].append({"form": entry.form, "release": entry.release, "manifest": digest,
                                  "records": entry.records, "drafts": entry.drafts})
        result["problems"].append(f"{entry.form} {entry.release or digest[:12]} is not installed, but {entry.records} "
                                  f"saved records and {entry.drafts} drafts need it")
    for entry, forms, text in formsplan.earlier_records(installed.items.values(), references, sources):
        result["earlier"].append({"form": entry.form, "manifest": entry.digest, "records": entry.records,
                                  "tables": list(entry.earlier), "forms": forms})
        result["notes"].append(text)


def _report_sources(result: dict, installed: Installed, database: formsdb.Database, quick: bool) -> None:
    tables, sources = database.tables(), formsdb.sources(database)
    database.read_columns(relation["table"] for source in sources.values() for relation in source.relations.values())
    users: Dict[str, List[str]] = {}
    for item in installed.items.values():
        if item["state"] == "active":
            for key in item.get("sources", ()):
                users.setdefault(key, []).append(item["id"])
    for key, source in sources.items():
        if formsdb.is_reserved(source, tables):
            continue
        faults = formsdb.relation_problems(database, source, tables)
        entry = {"key": key, "label": source.label, "write": source.write, "listed": source.listed,
                 "forms": sorted(users.get(key, ())), "problems": faults}
        if not faults and not quick:
            entry["rows"], late = formsdb.count_records(database, source)
            if late:
                faults.append(f"{key}: {late} rows were added to "
                              f"{source.relations['record']['table']} after it was frozen")
        result["problems"] += faults
        result["sources"].append(entry)
    result["notes"] += formsdb.table_notes(database, sources.values(), tables)
    if installed.inventory["sources"] and formsdb.SOURCE_TABLE in tables:
        found = formsdb.plan_inventory(database, installed.inventory, config.load().schema_province).problems
        result["problems"] += [text for text in found if text not in result["problems"]]


def _status(options) -> int:
    need_root("forms status")
    result = report(formsroot.Root(), _database(), options.quick)
    if options.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        _print_status(result, options.quick)
    return PROBLEM if result["problems"] else INCOMPLETE if result["unknown"] else 0


def _print_status(result: dict, quick: bool) -> None:
    print(f"generation  {result['generation'] or 'none, no form is installed'}")
    for title, state in (("active forms", "active"), ("earlier releases for saved records", "history"),
                         ("revoked", "revoked")):
        entries = [entry for entry in result["packages"] if entry["state"] == state]
        if not entries:
            continue
        print(f"\n{title}")
        for entry in entries:
            records = f"  {entry['records']} records" if "records" in entry else ""
            print(f"  {entry['id']} {entry['release']}{records}{'  required' if entry['required'] else ''}"
                  + (f"  {entry['health']}" if entry["health"] != "ok" else ""))
            for digest in entry.get("printCorrections", ()):
                print(f"    corrected print for {digest}")
    alone = [entry for entry in result["sources"] if not entry["forms"] and entry.get("rows") != 0]
    if alone:
        print("\nhistorical sources without a form (listed in the chart from the site inventory)")
        for entry in alone:
            rows = f"  {entry['rows']} rows" if "rows" in entry else ""
            print(f"  {entry['key']}  \"{entry['label']}\"{rows}")
    print()
    for text in result["problems"]:
        warn(text)
    for text in result["unknown"]:
        warn(f"not checked: {text}")
    for text in result["notes"]:
        log(f"note: {text}")
    if not result["problems"] and not result["unknown"]:
        log("the native forms are in order" + (" (quick check: CARLOS was not asked)" if quick else ""))


def check_lines() -> List[Tuple[str, str]]:
    """Result lines for `carlos-ctl check`."""
    try:
        root = formsroot.Root()
        if not root.schemas.available():
            return [("note", "the deployed carlos-emr has no native form engine; nothing to check")]
        result = report(root, _database(), quick=not formsverifier.available())
    except FormsError as exc:
        return [("bad", str(exc))]
    lines = [("bad", text) for text in result["problems"]]
    lines += [("note", text) for text in result["unknown"]]
    active = sum(entry["state"] == "active" for entry in result["packages"])
    if not lines:
        lines.append(("ok", f"{active} active form(s), every release of a saved record is installed"
                      if result["generation"] else "no native form package is installed"))
    return lines + [("note", text) for text in result["notes"]]


def _kept_packages(listing: str) -> Set[Tuple[str, str]]:
    """(form_id, digest[:12]) pairs backed up under the configured forms root's generations/ tree."""
    roots = []
    try:
        configured = formsroot.configured_root().rstrip("/")
    except FormsError:
        configured = ""
    for candidate in (configured, os.path.realpath(configured) if configured else ""):
        if candidate and candidate not in roots:
            roots.append(candidate)
    if not roots:
        return set(re.findall(r"/generations/[^/\n]+/packages/([^/\n]+)/[^/\n]+-([0-9a-f]{12})/manifest\.json$",
                              listing, re.MULTILINE))
    prefixes = tuple(f"{root}/generations/" for root in roots)
    pattern = re.compile(r"^[^/\n]+/packages/([^/\n]+)/[^/\n]+-([0-9a-f]{12})/manifest\.json$")
    kept: Set[Tuple[str, str]] = set()
    for line in listing.splitlines():
        for prefix in prefixes:
            if line.startswith(prefix):
                match = pattern.match(line[len(prefix):])
                if match:
                    kept.add((match.group(1), match.group(2)))
                break
    return kept


def _host_has_package(digest: str) -> bool:
    try:
        return formsroot.Root().find(digest) is not None
    except FormsError:
        return False


def missing_from_backup(references: Dict[str, formsdb.Reference], listing: str) -> Tuple[List[str], List[str]]:
    """Releases that restored records need and a listing of the backed up files lacks,
    and those that this host itself no longer has, so that no backup can have them."""
    kept = _kept_packages(listing)
    archived = set(re.findall(r"\.archive/([0-9a-f]{64})/[^/\n]+/manifest\.json$", listing, re.MULTILINE))
    files = set(listing.splitlines())
    missing, gone = [], []
    for digest, entry in sorted(references.items()):
        if not entry.records and not entry.drafts or (entry.form, digest[:12]) in kept:
            continue
        text = (f"{entry.form} {entry.release or digest[:12]} (sha256 {digest}), needed by {entry.records} records "
                f"and {entry.drafts} drafts")
        if not entry.earlier:
            missing.append(text)
        elif _host_has_package(digest):
            # An OSCAR19/CARLOS imported ledger pin whose v1 package IS installed on this host
            # must be present in the backup snapshot.
            missing.append(text)
        elif digest not in archived:
            here = formsroot.earlier_manifests(digest)
            if not here:
                if "MOUNTED" in entry.origins:
                    missing.append(text)
                else:
                    gone.append(text)
            elif files.isdisjoint(here):
                missing.append(text)
    return missing, gone


def check_drill(listing: Callable[[], Optional[str]]) -> bool:
    """After a restore drill: could the restored records be opened with the forms of the same backup?"""
    schema = util.env_get(util.BACKUP_ENV, "CARLOS_BACKUP_VERIFY_DB") or "carlos_restore_drill"
    try:
        references = formsdb.references(formsdb.Database(schema))
    except FormsError as exc:
        warn(f"the forms in the backup were not checked: {exc}")
        return False
    if not any(entry.records or entry.drafts for entry in references.values()):
        return True
    text = listing()
    if text is None:
        warn("the forms in the backup were not checked, because its files could not be listed")
        return False
    missing, gone = missing_from_backup(references, text)
    for item in missing:
        warn(f"the backup lacks a form release: {item}")
    for item in gone:
        log(f"note: this host has no files of a form release that CARLOS used before: {item}")
    if not missing:
        log("the backup has every form release that its records need" if not gone
            else "the backup has every form release that this host has")
    return not missing


# --- command line --------------------------------------------------------------

def _digest(text: str) -> str:
    if not matches("^[0-9a-f]{64}$", text):
        raise argparse.ArgumentTypeError("must be the full sha256 of a manifest")
    return text


def _positive(text: str) -> int:
    if not re.fullmatch("[1-9][0-9]{0,3}", text, re.ASCII):
        raise argparse.ArgumentTypeError("must be a number from 1 to 9999")
    return int(text)


def _add_grants(command: argparse.ArgumentParser, text: str) -> None:
    command.add_argument("--grants", action="append", default=[], metavar="FILE", help=text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="carlos-ctl forms", allow_abbrev=False,
                                     description="Install, check, remove and roll back native form packages.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(group, name, handler, text, changes=False):
        entry = group.add_parser(name, help=text, description=text, allow_abbrev=False)
        entry.set_defaults(handler=handler, verb=name, changes=changes)
        if changes:
            entry.add_argument("--dry-run", action="store_true", help="show and check the change, make none")
            entry.add_argument("--yes", action="store_true", help="do not ask for confirmation")
        return entry

    status = command(commands, "status", _status, "what is installed, how many records use it, and what is wrong")
    status.add_argument("--json", action="store_true", help="for monitoring")
    status.add_argument("--quick", action="store_true", help="neither ask CARLOS nor count historical rows")
    verify = command(commands, "verify", _verify, "check packages without installing them")
    verify.add_argument("package", nargs="+", metavar="DIR|ARCHIVE")
    _add_grants(verify, "also check that this file gives the packages what they ask for, and nothing else")
    install = command(commands, "install", _install, "install or update forms in a new generation", changes=True)
    install.add_argument("package", nargs="+", metavar="DIR|ARCHIVE")
    for grant in formsplan.GRANTS:
        install.add_argument(grant.option, action="append", default=[], dest=grant.member, metavar=grant.name.upper(),
                             help=f"{grant.help}; repeat for more")
    _add_grants(install, "the permissions of these packages, reviewed for exactly them; repeat for more files")
    install.add_argument("--fitting", action="store_true",
                         help="leave out the packages whose historical source this site does not have")
    install.add_argument("--required", action="store_true", help="refuse a later removal")
    install.add_argument("--history", action="store_true", help="only for records that were saved with this release")
    install.add_argument("--opens", action="append", default=[], type=_digest, metavar="SHA256",
                         help="this release was reviewed to present the records of that earlier manifest")
    install.add_argument("--print-correction", action="append", default=[], type=_digest, metavar="SHA256",
                         help="offer a corrected print for this earlier installed manifest only; repeat for more")
    install.add_argument("--unrevoke", action="store_true", help="install a release that was revoked here")
    remove = command(commands, "remove", _remove, "stop new records of a form; saved records stay readable", changes=True)
    remove.add_argument("id", metavar="ID", help="id of the form")
    remove.add_argument("--release", help="an earlier release instead of the active one")
    remove.add_argument("--revoke", action="store_true", help="never open this release again")
    remove.add_argument("--allow-required", action="store_true", help="also if the form is required")
    rollback = command(commands, "rollback", _rollback, "go back to an earlier generation", changes=True)
    rollback.add_argument("generation", nargs="?", metavar="GENERATION", help="default: the one before the current one")
    generations = command(commands, "list-generations", _list_generations, "the generations on this host")
    generations.add_argument("--json", action="store_true")
    prune = command(commands, "prune", _prune, "delete old generations that no record needs", changes=True)
    prune.add_argument("--keep", type=_positive, default=5, metavar="N", help="newest generations to keep (default 5)")
    inventory = commands.add_parser("inventory", help="where historical records are", allow_abbrev=False)
    parts = inventory.add_subparsers(dest="part", required=True, metavar="COMMAND")
    apply = command(parts, "apply", _apply_inventory, "register reviewed historical sources", changes=True)
    apply.add_argument("file", metavar="FILE")
    convert = command(commands, "convert-engine", _convert_engine,
                      "convert the MyISAM table of a historical source, with CARLOS stopped")
    convert.add_argument("relation", metavar="TABLE")
    convert.add_argument("--to", required=True, choices=["Aria"], help="the new storage engine")
    convert.add_argument("--dry-run", action="store_true", help="only the preflight checks")
    convert.add_argument("--confirm", metavar="TABLE", help="the name of the table again")
    step = convert.add_mutually_exclusive_group()
    step.add_argument("--revert", action="store_true", help="put the original table back")
    step.add_argument("--finish", action="store_true", help="delete the original table that was set aside")
    return parser


def cmd_forms(argv) -> int:
    options = _parser().parse_args(argv or ["--help"])
    if options.changes or options.verb == "convert-engine":
        need_root(f"forms {options.verb}")
    try:
        return options.handler(options)
    except FormsError as exc:
        die(str(exc), PROBLEM)

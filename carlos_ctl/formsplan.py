# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""What the next generation of native forms contains, decided before anything is written.

These functions only calculate. The rules that protect records are here:
a release that a saved record refers to stays installed, the release that was
active until now stays for editors that are still open, one release number
never stands for two contents, and nothing is granted that the operator did not
see.
"""

import shlex
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from . import formsroot
from .formsdb import Reference
from .formsjson import FormsError
from .formspackage import Package


@dataclass(frozen=True)
class Grant:
    """Something that a package can ask for and only the operator can give.

    `member` is its name in the policy and in Package."""
    member: str
    name: str
    allows: str
    help: str
    #: A release that only opens its saved records answers no address and no name.
    active_only: bool = False

    @property
    def option(self) -> str:
        return f"--grant-{self.name}"

    def argument(self, value: str) -> str:
        """What to add to the command, for a shell."""
        return f"{self.option} {shlex.quote(value)}"


GRANTS = (Grant("sources", "source", "may read and use the source", "let the package read and use this historical source"),
          Grant("settings", "setting", "may read the setting", "let the package read this setting of the site or the user"),
          Grant("addresses", "address", "answers the address", "let the package answer this address of CARLOS",
                active_only=True),
          Grant("names", "name", "answers to the name", "open this package for this original form name or form class",
                active_only=True))

#: An editor that was open when its release was replaced can still save. After
#: a day no session can hold one, and an unused release may go.
SETTLED = 24 * 3600


@dataclass
class Installed:
    """The generation in use, with every package checked."""
    name: Optional[str] = None
    items: Dict[str, dict] = field(default_factory=dict)
    packages: Dict[str, Package] = field(default_factory=dict)
    damaged: Dict[str, str] = field(default_factory=dict)
    inventory: dict = field(default_factory=lambda: formsroot.EMPTY_INVENTORY)

    @classmethod
    def load(cls, root: formsroot.Root, name: Optional[str] = None) -> "Installed":
        name = name or root.current()
        if name is None:
            return cls()
        found = cls(name=name, inventory=root.inventory(name))
        for item in root.policy(name):
            found.items[item["manifest"]] = item
            try:
                found.packages[item["manifest"]] = root.package(name, item)
            except FormsError as exc:
                found.damaged[item["manifest"]] = str(exc)
        return found

    def active(self, form: str) -> Optional[dict]:
        return next((item for item in self.items.values() if item["id"] == form and item["state"] == "active"), None)

    def openable(self) -> Set[str]:
        return openable(self.items.values())


def openable(items: Iterable[dict]) -> Set[str]:
    """Manifests whose records can be opened: installed releases, and what active releases may present."""
    found = set()
    for item in items:
        if item["state"] != "revoked":
            found.add(item["manifest"])
        if item["state"] == "active":
            found.update(item.get("opens", ()))
    return found


def closed_records(items: Iterable[dict], refused: Set[str],
                   references: Optional[Dict[str, Reference]]) -> Dict[str, List[str]]:
    """Form and manifests whose saved records nothing opens, because CARLOS refuses the installed releases.
    Without an answer from the database these are all manifests that could have records."""
    items = [item for item in items if item["state"] != "revoked"]
    usable = openable(item for item in items if item["manifest"] not in refused)
    closed: Dict[str, Set[str]] = {}
    for item in items:
        if item["manifest"] in refused:
            closed.setdefault(item["id"], set()).update(openable([item]) - usable)
    if references is not None:
        saved = {digest for digest, entry in references.items() if entry.records and not entry.earlier}
        closed = {form: digests & saved for form, digests in closed.items()}
    return {form: sorted(digests) for form, digests in sorted(closed.items()) if digests}


def earlier_records(items: Iterable[dict], references: Dict[str, Reference],
                    sources: Dict[str, dict]) -> List[Tuple[Reference, List[str], str]]:
    """Records that an earlier test version of the forms wrote, the active forms that now stand for their table,
    and a sentence about them. Such a form reads the record through the columns of its table, so the release
    that wrote it is not needed."""
    items = list(items)
    forms: Dict[str, Set[str]] = {}
    for item in items:
        for key in item.get("sources", ()) if item["state"] == "active" else ():
            if key in sources:
                forms.setdefault(sources[key]["relations"]["record"]["table"].lower(), set()).add(item["id"])
    found = []
    for digest, entry in sorted(references.items()):
        if entry.earlier and digest not in openable(items):
            names = sorted(set().union(*(forms.get(table.lower(), ()) for table in entry.earlier)))
            found.append((entry, names, f"an earlier test version of the forms wrote {entry.records} "
                                        f"record{'s' if entry.records > 1 else ''} in "
                                        f"{', '.join(entry.earlier)} (release {digest}). "
                                        + (f"They can be opened with {', '.join(names)}" if names else
                                           "A form for that table can open them")))
    return found


@dataclass
class Plan:
    items: Dict[str, dict]
    inventory: dict
    #: Intact packages by digest. A package of this command replaces a damaged installed copy.
    packages: Dict[str, Package] = field(default_factory=dict)
    lines: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    unchecked: List[str] = field(default_factory=list)
    changed: bool = False
    content: Optional[str] = None
    #: Digests of forms that the administrator stops with this change.
    stopped: Set[str] = field(default_factory=set)

    def say(self, what: str, text: str, *details: str) -> None:
        self.lines.append(f"  {what:<10} {text}")
        self.lines += [f"  {'':<10}   {detail}" for detail in details]


@dataclass
class Request:
    """What the operator asked an install for."""
    packages: Sequence[Package]
    #: Granted with this command, by member of the policy.
    grants: Dict[str, Set[str]] = field(default_factory=dict)
    opens: Tuple[str, ...] = ()
    print_corrections: Tuple[str, ...] = ()
    required: bool = False
    history: bool = False
    unrevoke: bool = False
    #: By digest and member: what a reviewed file grants to exactly one package.
    reviewed: Dict[str, Dict[str, FrozenSet[str]]] = field(default_factory=dict)


@dataclass
class Site:
    """What is known about the site. `references` is None if the database did not answer."""
    references: Optional[Dict[str, Reference]]
    #: Inventory entries by key, from the installed inventory and native_form_source.
    sources: Dict[str, dict]
    province: str

    def records(self, form: str) -> int:
        return sum(entry.records for entry in (self.references or {}).values() if entry.form == form)

    def uses(self, digest: str) -> int:
        entry = (self.references or {}).get(digest)
        return entry.records if entry else 0


def install(installed: Installed, request: Request, site: Site) -> Plan:
    plan = start(installed)
    packages = sorted(request.packages, key=lambda package: package.id)
    refuse_repeats(packages)
    _refuse_unknown_options(packages, request)
    missing = []
    for package in packages:
        plan.packages[package.digest] = package
        given = _put(plan, installed, package, request, site)
        missing += [(package, grant, key) for grant in GRANTS
                    if not grant.active_only or plan.items[package.digest]["state"] == "active"
                    for key in getattr(package, grant.member) if key not in given[grant.member]]
    if missing:
        raise FormsError("these packages ask for something that nobody granted to them:\n"
                         + "\n".join(f"  {package.id} {package.release}: {grant.name} {key}"
                                     for package, grant, key in missing)
                         + "\nA source holds earlier records. A form that gets an address or a name replaces the page "
                         "that CARLOS has there, for everyone.\nIf all of this belongs to these forms, repeat the "
                         "command with\n  " + " ".join(dict.fromkeys(grant.argument(key) for _, grant, key in missing)))
    _check_sources(plan, packages, site)
    if plan.changed:
        _drop_unused(plan, installed, site, keep=request.print_corrections)
    _check_records(plan, installed, site)
    plan.notes += [text for _, forms, text in earlier_records(plan.items.values(), site.references or {},
                                                              site.sources) if forms]
    return plan


def start(installed: Installed) -> Plan:
    return Plan({digest: dict(item) for digest, item in installed.items.items()}, installed.inventory,
                dict(installed.packages))


def refuse_repeats(packages: Sequence[Package]) -> None:
    seen: Dict[str, str] = {}
    for package in packages:
        if package.id in seen:
            raise FormsError(f"{package.id} is given twice; install its releases one after the other")
        seen[package.id] = package.path


def _refuse_unknown_options(packages: Sequence[Package], request: Request) -> None:
    for grant in GRANTS:
        unused = request.grants.get(grant.member, set()) - {key for package in packages
                                                            for key in getattr(package, grant.member)}
        if unused:
            raise FormsError(f"no package of this command asks for the {grant.name} {', '.join(sorted(unused))}")
    for flag, digests in (("--opens", request.opens), ("--print-correction", request.print_corrections)):
        if digests and len(packages) != 1:
            raise FormsError(f"{flag} is a decision about one package; install that package alone")
        if digests and request.history:
            raise FormsError(f"{flag} needs the package to be active; do not combine it with --history")


def _version(release: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in release.split("."))


def granted(items: Iterable[dict], package: Package, member: str) -> Set[str]:
    """What the operator gave this form before: to its active release, and to exactly this package."""
    return {key for item in items for key in item.get(member, ())
            if item["manifest"] == package.digest or (item["id"], item["state"]) == (package.id, "active")}


def _put(plan: Plan, installed: Installed, package: Package, request: Request, site: Site) -> Dict[str, Set[str]]:
    """Add one package to the plan. Returns everything that is granted to it."""
    name, item, old = f"{package.id} {package.release}", plan.items.get(package.digest), installed.active(package.id)
    for other in plan.items.values():
        if (other["id"], other["release"]) == (package.id, package.release) and other["manifest"] != package.digest:
            raise FormsError(f"{name} is already installed with other content (sha256 {other['manifest']}). "
                             "A changed form needs a new release number.")
    if item is not None and item["state"] == "revoked" and not request.unrevoke:
        raise FormsError(f"{name} was revoked on this site; --unrevoke installs it again")
    reviewed = request.reviewed.get(package.digest, {})
    grants = {grant.member: request.grants.get(grant.member, set()) | reviewed.get(grant.member, set())
              | granted(installed.items.values(), package, grant.member) for grant in GRANTS}
    state = "active"
    if request.history and (item is None or item["state"] != "active"):
        state = "history"
    elif old is not None and item is not old and _version(package.release) < _version(old["release"]):
        raise FormsError(f"{name} is older than the active release {old['release']}. Use --history to install it "
                         "only for the records that were saved with it, or 'carlos-ctl forms rollback'.")
    new = {"id": package.id, "release": package.release, "manifest": package.digest, "path": package.directory,
           "state": state, "operations": list(package.operations),
           **{grant.member: sorted(grants[grant.member] & set(getattr(package, grant.member))) for grant in GRANTS
              if state == "active" or not grant.active_only},
           "opens": sorted({*request.opens, *(item or {}).get("opens", ())}),
           "printCorrections": sorted({*request.print_corrections, *(item or {}).get("printCorrections", ())}),
           "required": state == "active" and (request.required or bool((old or {}).get("required")))}
    new = {key: value for key, value in new.items() if value not in ([], False)}
    if item is not None and _same(item, new):
        if package.digest in installed.damaged:
            plan.changed = True
            plan.say("repair", name, "the installed copy is damaged and will be replaced")
        else:
            plan.say("unchanged", name)
        return grants
    plan.changed = True
    details = [f"sha256 {package.digest}", package.summary(), _storage(package)]
    before = old or item or {}
    for grant in GRANTS:
        details += _added(grant.allows, new, before, grant.member)
    details += _added("may use the operation", new, before, "operations")
    if new.get("opens"):
        details.append("presents records of " + ", ".join(digest[:12] for digest in new["opens"]))
    if new.get("required"):
        details.append("required: 'forms remove' refuses it")
    title = f'"{package.title}" ({package.language})'
    if state == "history":
        plan.say("history", f"{name}  {title}", "opens the records that were saved with it, no new records", *details)
    elif old is None or old["manifest"] == package.digest:
        plan.say("new" if item is None else "change", f"{name}  {title}", *details)
    else:
        if old["manifest"] in plan.items:
            _retire(plan.items[old["manifest"]])
        for digest in sorted(set(old.get("printCorrections", ())) - set(new.get("printCorrections", ()))):
            plan.warnings.append(f"{name} will no longer offer a corrected print for {digest}. "
                                 "Use --print-correction again to enable it for this release.")
        records = f"{site.uses(old['manifest'])}" if site.references is not None else "the"
        plan.say("update", f"{package.id} {old['release']} -> {package.release}  {title}",
                 f"{records} saved records of {old['release']} keep that release", *details)
    plan.items[package.digest] = new
    _check_print_corrections(plan, new, site)
    return grants


def _retire(item: dict, state: str = "history") -> None:
    item["state"] = state
    item.pop("required", None)
    item.pop("printCorrections", None)


def _check_print_corrections(plan: Plan, new: dict, site: Site) -> None:
    """The operator chooses the exact releases. CARLOS checks their report compatibility."""
    for digest in new.get("printCorrections", ()):
        original = plan.items.get(digest)
        if (not original or original["state"] != "history" or original["id"] != new["id"]
                or _version(original["release"]) >= _version(new["release"])):
            raise FormsError(f"--print-correction {digest} needs an earlier installed, non-revoked release "
                             f"of {new['id']}")
        count = f" ({site.uses(digest)} saved records)" if site.references is not None else ""
        plan.say("print only", f"{new['id']} {original['release']} via {new['release']}{count}", digest)
    if new["state"] == "active" and (new.get("opens") or new.get("printCorrections")):
        active = [item for item in plan.items.values() if item["state"] == "active"]
        readers = {digest for item in active for digest in item.get("opens", ())}
        printers = {digest for item in active for digest in item.get("printCorrections", ())}
        if readers & printers:
            raise FormsError("--opens and --print-correction cannot target the same manifest: "
                             + ", ".join(sorted(readers & printers)))


def _forget_print_target(plan: Plan, digest: str) -> None:
    """An earlier package that leaves the catalogue or is revoked cannot be printed."""
    for item in plan.items.values():
        if digest in item.get("printCorrections", ()):
            rest = [source for source in item["printCorrections"] if source != digest]
            if rest:
                item["printCorrections"] = rest
            else:
                del item["printCorrections"]
            plan.say("stop print", f"corrected print for {digest} is no longer available")


def _same(item: dict, new: dict) -> bool:
    def normal(entry):
        return {key: sorted(value) if isinstance(value, list) else value
                for key, value in entry.items() if value not in ([], False)}
    return normal(item) == normal(new)


def _storage(package: Package) -> str:
    if package.backend == "mapped":
        return f"stores records in the source {package.stores_in}"
    if package.stores_in:
        return f"stores records in CARLOS and continues the frozen source {package.stores_in}"
    return "stores records in CARLOS"


def _added(text: str, new: dict, old: dict, member: str) -> List[str]:
    earlier = set(old.get(member, ()))
    return [f"{text} {key}" + ("" if key in earlier or not old else " (NEW)") for key in new.get(member, ())]


def misfits(packages: Sequence[Package], site: Site) -> List[Tuple[Package, str]]:
    """Packages that ask for historical records which this site does not have, and why."""
    found = []
    for package in packages:
        lacking = [key for key in package.sources if key not in site.sources]
        provinces = site.sources.get(package.stores_in or "", {}).get("provinces")
        if lacking:
            found.append((package, f"this site does not have the source {', '.join(lacking)}"))
        elif provinces and site.province.upper() not in provinces:
            found.append((package, f"its source {package.stores_in} belongs to {', '.join(provinces)} "
                                   "and not to this site"))
    return found


def with_write_modes(inventory: dict, stored: Dict[str, Optional[str]]) -> dict:
    """An entry may leave its write mode out, and the database keeps the stored one. CARLOS checks a
    generation without the database and reads such an entry as 'none', so the generation names the mode."""
    return {**inventory, "sources": [{**item, "write": stored[item["key"]]}
                                     if "write" not in item and stored.get(item["key"]) else item
                                     for item in inventory["sources"]]}


def _check_sources(plan: Plan, packages: Sequence[Package], site: Site) -> None:
    """Every granted source must be known, and one source is written by one form."""
    known = {item["key"] for item in plan.inventory["sources"]}
    missing = misfits(packages, site)
    if missing:
        raise FormsError("these packages do not fit this site:\n"
                         + "\n".join(f"  {package.id} {package.release}: {reason}" for package, reason in missing)
                         + "\n'carlos-ctl forms inventory apply FILE' registers historical sources"
                         + (", and --fitting installs the other packages." if site.references is not None
                            else "; the database did not answer."))
    modes = []
    for package in packages:
        for key in package.sources:
            if key not in known:
                # The generation then describes everything that it grants.
                plan.inventory = {**plan.inventory, "sources": [*plan.inventory["sources"], site.sources[key]]}
                known.add(key)
    plan.inventory = with_write_modes(plan.inventory, {key: source.get("write") for key, source in site.sources.items()})
    for package in packages:
        if package.stores_in is None or plan.items[package.digest]["state"] != "active":
            continue
        source = site.sources[package.stores_in]
        expected = "append" if package.backend == "mapped" else "frozen"
        if source.get("write", "none") != expected:
            modes.append(f"  {package.id} {package.release}: {package.stores_in} needs write mode '{expected}'; "
                         f"it is '{source.get('write', 'none')}'")
        for digest, item in plan.items.items():
            other = plan.packages.get(digest)
            if (item["state"] == "active" and other is not None and other.id != package.id
                    and other.stores_in == package.stores_in):
                raise FormsError(f"{package.id} and {other.id} both want to keep their records in the source "
                                 f"{package.stores_in}; only one active form can")
    if modes:
        raise FormsError("these packages cannot keep their records in their source yet:\n" + "\n".join(modes)
                         + "\nReview and change it with 'carlos-ctl forms inventory apply FILE'.")


def _drop_unused(plan: Plan, installed: Installed, site: Site, *, keep: Tuple[str, ...] = ()) -> None:
    """Forget old releases that no record refers to. Without the database nothing is forgotten."""
    if site.references is None or installed.name is None or formsroot.age(installed.name) < SETTLED:
        return
    for digest, item in installed.items.items():
        if item["state"] == "history" and digest not in site.references and digest not in keep \
                and plan.items[digest]["state"] == "history":
            del plan.items[digest]
            _forget_print_target(plan, digest)
            plan.say("drop", f"{item['id']} {item['release']}", "no saved record refers to it")


def _check_records(plan: Plan, installed: Installed, site: Site) -> None:
    """No record that can be opened now may become unreadable."""
    lost = installed.openable() - openable(plan.items.values())
    if site.references is not None:
        # CARLOS reads what an earlier test version wrote without its release.
        lost &= {digest for digest, entry in site.references.items() if not entry.earlier}
    if lost:
        raise FormsError("after this change nothing could open the records of "
                         + ", ".join(sorted(lost)) + ". The active release was allowed to present them; "
                         "if the new one was reviewed for that too, repeat --opens for each of them.")


def remove(installed: Installed, form: str, site: Site, *, release: Optional[str] = None, revoke: bool = False,
           allow_required: bool = False) -> Plan:
    plan = start(installed)
    plan.changed = True
    found = [item for item in plan.items.values() if item["id"] == form
             and (item["release"] == release if release else item["state"] == "active")]
    if not found:
        raise FormsError(f"{form}{' ' + release if release else ''} is not "
                         + ("installed" if release else "an active form of this site"))
    item = found[0]
    if item.get("required") and not allow_required:
        raise FormsError(f"{form} is required on this site; --allow-required removes it")
    was_active = item["state"] == "active"
    if item["state"] == ("revoked" if revoke else "history"):
        raise FormsError(f"{form} {item['release']} is already {item['state']}")
    if item["state"] == "revoked":
        raise FormsError(f"{form} {item['release']} is revoked; 'forms install --unrevoke' brings it back")
    records = f"{site.uses(item['manifest'])}" if site.references is not None else "the"
    _retire(item, "revoked" if revoke else "history")
    if revoke:
        _forget_print_target(plan, item["manifest"])
        plan.say("revoke", f"{form} {item['release']}",
                 f"{records} records that were saved with it can no longer be opened with this form",
                 "the records themselves stay in the database")
    else:
        plan.say("remove", f"{form} {item['release']}", "no new records",
                 f"{records} records that were saved with it can still be opened")
        _check_records(plan, installed, site)
    _drop_unused(plan, installed, site)
    if was_active:
        plan.warnings.append(f"{form} has no active release after this change")
    return plan


def rollback(installed: Installed, target: Installed, site: Site, find) -> Plan:
    """Return to an earlier generation without losing what happened since.

    Releases that records were saved with in the meantime come along as history,
    a revoked release stays revoked, and the site inventory stays the current
    one. `find(digest)` looks for an intact copy and its policy in all generations.
    """
    plan = Plan({digest: dict(item) for digest, item in target.items.items()},
                installed.inventory if installed.name else target.inventory, dict(target.packages), content=target.name)
    wanted = installed.openable()
    if site.references is not None:
        # Records of the forms before this engine only count if a package was allowed to present them.
        wanted = {digest for digest, entry in site.references.items() if digest in wanted or not entry.earlier}
    for digest in sorted(wanted - openable(plan.items.values())):
        item, package = installed.items.get(digest), installed.packages.get(digest)
        if package is None:
            # With what was granted to it there, unless the generation in use says something else.
            found, package = find(digest) or (None, None)
            item = item or found
        if package is None or digest in plan.items:
            continue
        kept = dict(item)
        if kept["state"] == "active":
            _retire(kept)
        plan.items[digest], plan.packages[digest] = kept, package
        plan.changed = True
        plan.say("keep", f"{kept['id']} {kept['release']}", f"{site.uses(digest)} saved records refer to it"
                 if site.references is not None else "saved records can refer to it")
    for digest, item in installed.items.items():
        if item["state"] == "revoked" and plan.items.get(digest, {}).get("state") != "revoked":
            package = plan.packages.get(digest) or installed.packages.get(digest)
            if package is not None:
                plan.changed = True
                plan.items[digest], plan.packages[digest] = dict(item), package
                _forget_print_target(plan, digest)
                plan.say("revoked", f"{item['id']} {item['release']}", "stays revoked")
    if plan.inventory != target.inventory:
        plan.changed = True
        plan.say("keep", "the current site inventory")
    plan.lines += changes(installed, plan.items)
    lost = wanted - openable(plan.items.values()) - {digest for digest, item in plan.items.items()
                                                     if item["state"] == "revoked"}
    for digest in sorted(lost):
        reference = (site.references or {}).get(digest)
        what = f"{reference.records} records of {reference.form}" if reference else "records"
        plan.warnings.append(f"{what} need the release {digest[:12]}, which is not installed after this change")
    return plan


def changes(installed: Installed, items: Dict[str, dict]) -> List[str]:
    """One line for each form that has another active release afterwards."""
    before, after = ({item["id"]: item["release"] for item in some if item["state"] == "active"}
                     for some in (installed.items.values(), items.values()))
    return [f"  {form}: {before.get(form, 'not active')} -> {after.get(form, 'not active')}"
            for form in sorted(before.keys() | after.keys()) if before.get(form) != after.get(form)]

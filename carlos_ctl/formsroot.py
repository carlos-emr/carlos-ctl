# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""The installed native forms on disk.

    <root>/CURRENT               name of the generation in use, one line
    <root>/HISTORY               every change, for a rollback and for an operator
    <root>/generations/<name>/   policy.json, inventory.json and packages/

A generation is never changed after it exists. A change writes a complete new
one below a hidden name, makes it durable, gives it its name, and only then
replaces CURRENT with one rename. Whatever stops the change before that rename,
CARLOS keeps using the old generation; whatever stops it afterwards, the new one
is already complete. CARLOS notices the change itself, so nothing restarts.
"""

import calendar
import contextlib
import fcntl
import glob
import grp
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from . import formsjson, formspackage, o19props, util
from .formsjson import FormsError
from .formspackage import Package

PROPERTY = "carlos.forms.root"
EARLIER_PROPERTY = "structured_forms_root"
DEFAULT_ROOT = os.path.join(util.STATE, "native-forms")
SERVICE_GROUP = "carlos"
GENERATION = re.compile(r"[0-9]{14}-[0-9a-f]{12}", re.ASCII)
EMPTY_INVENTORY = {"format": 1, "sources": []}
_STAGING, _DELETED = ".staging-", ".deleted-"
_DIRECTORY, _FILE = 0o750, 0o640


def owner() -> Tuple[int, int]:
    """Root owns the forms, so the application can read and never change them."""
    try:
        return 0, grp.getgrnam(SERVICE_GROUP).gr_gid
    except KeyError:
        raise FormsError(f"the group '{SERVICE_GROUP}' does not exist; is carlos-emr installed?") from None


def configured_root() -> str:
    path = _java_option() or _property(PROPERTY) or DEFAULT_ROOT
    if not os.path.isabs(path) or os.path.normpath(path) != path.rstrip("/") or path.rstrip("/") == "":
        raise FormsError(f"{PROPERTY} in {util.PROPERTIES} or {util.ENV_FILE} must be a plain absolute directory")
    return path.rstrip("/")


def _property(name: str) -> str:
    """Read as CARLOS reads it: '=', ':' or white space may stand after the name."""
    try:
        with open(util.PROPERTIES, encoding=util.PROPERTIES_ENCODING, newline="") as fh:
            return dict(o19props.parse_properties_text(fh.read())).get(name, "").strip()
    except OSError:
        return ""


def _java_option() -> str:
    """The same setting as a Java option. CARLOS takes that before the property."""
    options, start = (util.env_get(util.ENV_FILE, "CARLOS_JAVA_OPTS") or "").strip("'"), f"-D{PROPERTY}="
    return next((option[len(start):] for option in reversed(options.split()) if option.startswith(start)), "")


def _is_v1_root(path: str) -> bool:
    return os.path.exists(os.path.join(path, "CURRENT")) or os.path.isdir(os.path.join(path, "generations"))


def earlier_manifests(digest: str) -> List[str]:
    """Where this host has a release of the forms that CARLOS had before this engine.

    Those have no generations. The release in use is <root>/<id>, and an older one
    is <root>.archive/<sha256>/<id>.
    """
    candidates = []
    earlier = _property(EARLIER_PROPERTY).rstrip("/")
    if earlier and os.path.isabs(earlier):
        candidates.append(earlier)
    option = _java_option().rstrip("/")
    if option and os.path.isabs(option) and option not in candidates and not _is_v1_root(option):
        candidates.append(option)
    found: List[str] = []
    seen = set()
    for root in candidates:
        used = [path for path in glob.glob(os.path.join(glob.escape(root), "*", "manifest.json"))
                if _sha256(path) == digest]
        archived = glob.glob(os.path.join(glob.escape(f"{root}.archive"), digest, "*", "manifest.json"))
        for path in used + archived:
            if path not in seen:
                seen.add(path)
                found.append(path)
    return found


def _sha256(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError:
        return None


@dataclass(frozen=True)
class Change:
    """One line of HISTORY. `content` is the generation whose packages came into use."""
    when: str
    action: str
    before: str
    after: str
    content: str


class Root:
    def __init__(self, path: Optional[str] = None, schemas: Optional[formsjson.Schemas] = None):
        self.path = path or configured_root()
        self.schemas = schemas or formsjson.Schemas()

    # --- reading ---------------------------------------------------------------

    def _at(self, *parts: str) -> str:
        return os.path.join(self.path, *parts)

    def generation(self, name: str) -> str:
        if not GENERATION.fullmatch(name):
            raise FormsError(f"{name[:80]!r} is not a generation name")
        return self._at("generations", name)

    def exists(self) -> bool:
        return os.path.isdir(self.path)

    def current(self) -> Optional[str]:
        """The generation in use, or None when no form was ever installed."""
        try:
            with open(self._at("CURRENT"), "rb") as fh:
                name = fh.read(256).decode("ascii", "replace")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise FormsError(f"cannot read {self._at('CURRENT')}: {exc.strerror}") from None
        name = name.removesuffix("\n")
        if not GENERATION.fullmatch(name):
            raise FormsError(f"{self._at('CURRENT')} does not name a generation; "
                             "'carlos-ctl forms rollback GENERATION' replaces it")
        return name

    def names(self) -> List[str]:
        """Complete generations, oldest first."""
        try:
            return sorted(name for name in os.listdir(self._at("generations")) if GENERATION.fullmatch(name))
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise FormsError(f"cannot read {self._at('generations')}: {exc.strerror}") from None

    def _document(self, name: str, kind: str) -> Any:
        path = os.path.join(self.generation(name), kind + ".json")
        try:
            with open(path, "rb") as fh:
                value = formsjson.parse(fh.read(), path)
        except OSError as exc:
            raise FormsError(f"cannot read {path}: {exc.strerror}") from None
        self.schemas.check(value, kind, path)
        return value

    def policy(self, name: str) -> List[dict]:
        """The packages of a generation, checked against each other."""
        value = self._document(name, "policy")
        if value["generation"] != name:
            raise FormsError(f"the policy in generation {name} belongs to {value['generation']}")
        active, digests = set(), set()
        for item in value["packages"]:
            if item["path"] != formspackage.directory_of(item["id"], item["release"], item["manifest"]):
                raise FormsError(f"the policy of generation {name} has a wrong path for {item['id']}")
            if item["manifest"] in digests or (item["state"] == "active" and item["id"] in active):
                raise FormsError(f"the policy of generation {name} lists {item['id']} twice")
            digests.add(item["manifest"])
            if item["state"] == "active":
                active.add(item["id"])
        return value["packages"]

    def inventory(self, name: Optional[str]) -> dict:
        return EMPTY_INVENTORY if name is None else self._document(name, "inventory")

    def package(self, name: str, item: dict) -> Package:
        """An installed package after a complete check of its bytes."""
        package = formspackage.load(os.path.join(self.generation(name), item["path"]), self.schemas, item["manifest"])
        if (package.id, package.release) != (item["id"], item["release"]):
            raise FormsError(f"{package.path} is {package.id} {package.release}, "
                             f"the policy says {item['id']} {item['release']}")
        return package

    def find(self, digest: str) -> Optional[Tuple[dict, Package]]:
        """An intact copy of a release in any generation, the newest first, with its line of that policy."""
        for name in reversed(self.names()):
            try:
                for item in self.policy(name):
                    if item["manifest"] == digest:
                        return item, self.package(name, item)
            except FormsError:
                continue  # this copy or its generation is damaged: an older one can be intact
        return None

    def unprotected(self, name: str) -> List[str]:
        """Places that someone other than root could change, or that the service user cannot read."""
        uid, gid = owner()
        found = []
        base = self.generation(name)
        places = [self.path, self._at("generations"), self._at("CURRENT")]
        for parent, directories, files in os.walk(base):
            places.append(parent)
            places += [os.path.join(parent, entry) for entry in files]
            places += [os.path.join(parent, entry) for entry in directories
                       if os.path.islink(os.path.join(parent, entry))]
        for place in places:
            info = os.lstat(place)
            readable = 0o050 if stat.S_ISDIR(info.st_mode) else 0o040
            if (stat.S_ISLNK(info.st_mode) or (info.st_uid, info.st_gid) != (uid, gid)
                    or info.st_mode & 0o022 or info.st_mode & readable != readable):
                found.append(os.path.relpath(place, self.path))
        return found

    # --- HISTORY -----------------------------------------------------------------

    def changes(self) -> List[Change]:
        try:
            with open(self._at("HISTORY"), encoding="ascii", errors="replace") as fh:
                lines = [line.split() for line in fh]
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise FormsError(f"cannot read {self._at('HISTORY')}: {exc.strerror}") from None
        return [Change(*fields) for fields in lines
                if len(fields) == 5 and all(GENERATION.fullmatch(name) for name in fields[3:])]

    def before(self, name: str) -> Optional[str]:
        """The generation that `name` replaced when it was made. A rollback is
        not a step of its own: going back twice goes back two changes."""
        for change in reversed(self.changes()):
            if change.after != name:
                continue
            if change.action != "rollback":
                return change.before if GENERATION.fullmatch(change.before) else None
            name = change.content
        return None

    # --- changing ----------------------------------------------------------------

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """One change at a time. Also removes what an interrupted change left behind."""
        made = self._prepare()
        generations = self._at("generations")
        fd = os.open(generations, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise FormsError("another 'carlos-ctl forms' change is running; nothing was done") from None
            if not (os.path.isdir(generations) and os.path.samestat(os.fstat(fd), os.stat(generations))):
                raise FormsError("another 'carlos-ctl forms' change has just ended; repeat the command")
            for entry in os.listdir(generations):
                if entry.startswith((_STAGING, _DELETED)):
                    shutil.rmtree(self._at("generations", entry))
            try:
                yield
            finally:
                # A first install that was refused leaves nothing. A directory with content stays.
                for path in reversed(made):
                    with contextlib.suppress(OSError):
                        os.rmdir(path)
        finally:
            os.close(fd)

    def _prepare(self) -> List[str]:
        """Create the root, or finish what an interrupted first install began. Returns what was not there."""
        uid, gid = owner()
        made = []
        for path in (self.path, self._at("generations")):
            try:
                if not os.path.lexists(path):
                    os.mkdir(path, 0o700)
                    made.append(path)
                info = os.lstat(path)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
                    raise FormsError(f"{path} must be a directory that only root can write to")
                if (info.st_gid, stat.S_IMODE(info.st_mode)) != (gid, _DIRECTORY):
                    os.chown(path, uid, gid)
                    os.chmod(path, _DIRECTORY)
                    sync_directory(path)
                    sync_directory(os.path.dirname(path))
            except OSError as exc:
                raise FormsError(f"cannot prepare {path}: {exc.strerror}") from None
        return made

    def create(self, packages: Sequence[Tuple[dict, Package]], inventory: dict) -> str:
        """Write a complete new generation and return its name. It is not in use yet.

        `packages` pairs each policy entry with the checked package to copy.
        """
        policy = compose(packages, inventory, self._moment(), self.schemas)
        name = policy["generation"]
        self._require_space(packages)
        staging = self._at("generations", _STAGING + name)
        try:
            fill(staging, policy, inventory, packages, owner())
            os.rename(staging, self.generation(name))
            sync_directory(self._at("generations"))
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise FormsError(f"cannot write the new generation: {exc.strerror}. "
                             "The generation in use did not change.") from None
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return name

    def _moment(self) -> str:
        """UTC now, and later than every generation here even if the clock went back."""
        moment, names = int(time.time()), self.names()
        if names:
            moment = max(moment, _seconds(names[-1]) + 1)
        return time.strftime("%Y%m%d%H%M%S", time.gmtime(moment))

    def _require_space(self, packages: Sequence[Tuple[dict, Package]]) -> None:
        needed = sum(package.size for _, package in packages) + (64 << 20)
        free = shutil.disk_usage(self.path).free
        if free < needed:
            raise FormsError(f"{self.path} needs {needed >> 20} MiB for the new generation "
                             f"and has {free >> 20} MiB free")

    def use(self, name: str, action: str, content: Optional[str] = None) -> None:
        """Make a generation the one in use. The rename of CURRENT is the change."""
        before = "-"
        with contextlib.suppress(FormsError):  # a rollback also repairs an unreadable CURRENT
            before = self.current() or "-"
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            history = b""
            with contextlib.suppress(FileNotFoundError):
                with open(self._at("HISTORY"), "rb") as fh:
                    history = fh.read()
            if history and not history.endswith(b"\n"):
                history += b"\n"
            line = f"{when} {action} {before} {name} {content or name}\n"
            self._replace("HISTORY", history + line.encode("ascii"))
            self._replace("CURRENT", name.encode("ascii") + b"\n")
        except OSError as exc:
            raise FormsError(f"cannot switch to generation {name}: {exc.strerror}. "
                             f"'carlos-ctl forms status' shows which generation is in use.") from None

    def _replace(self, file: str, data: bytes) -> None:
        temporary = self._at(f".{file}.new")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        _write(temporary, [data], owner())
        os.rename(temporary, self._at(file))
        sync_directory(self.path)

    def delete(self, name: str) -> None:
        """Remove a generation that is not in use. Never leaves half of one under its name."""
        if name == self.current():
            raise FormsError(f"generation {name} is in use")
        hidden = self._at("generations", _DELETED + name)
        try:
            os.rename(self.generation(name), hidden)
            sync_directory(self._at("generations"))
            shutil.rmtree(hidden)
        except OSError as exc:
            raise FormsError(f"cannot delete generation {name}: {exc.strerror}") from None


def _seconds(name: str) -> int:
    try:
        return calendar.timegm(time.strptime(name[:14], "%Y%m%d%H%M%S"))
    except ValueError:
        return 0  # fourteen digits that are no moment: nothing this tool wrote


def age(name: str) -> float:
    """Seconds since a generation was written."""
    return time.time() - _seconds(name)


def compose(packages: Iterable[Tuple[dict, Package]], inventory: dict, moment: str,
            schemas: formsjson.Schemas) -> dict:
    """The policy of a new generation. Its name says when it was made and what it holds."""
    entries = sorted(({**item, "path": package.directory} for item, package in packages),
                     key=lambda item: (item["id"], item["state"], item["path"]))
    content = hashlib.sha256(formsjson.dump({"packages": entries, "inventory": inventory})).hexdigest()
    policy = {"format": 1, "generation": f"{moment}-{content[:12]}", "packages": entries}
    schemas.check(policy, "policy", "the new policy")
    schemas.check(inventory, "inventory", "the new inventory")
    return policy


@contextlib.contextmanager
def candidate(packages: Sequence[Tuple[dict, Package]], inventory: dict, schemas: formsjson.Schemas) -> Iterator[str]:
    """A throwaway generation outside the installed root, for a check only."""
    policy = compose(packages, inventory, time.strftime("%Y%m%d%H%M%S", time.gmtime()), schemas)
    owned_by = owner() if os.geteuid() == 0 else (os.geteuid(), os.getegid())
    with tempfile.TemporaryDirectory(prefix="carlos-forms-", dir="/var/tmp") as parent:
        os.chown(parent, *owned_by)
        os.chmod(parent, _DIRECTORY)
        directory = os.path.join(parent, policy["generation"])
        try:
            fill(directory, policy, inventory, packages, owned_by)
        except OSError as exc:
            raise FormsError(f"cannot write a copy for the check: {exc.strerror}") from None
        yield directory


def fill(directory: str, policy: dict, inventory: dict, packages: Iterable[Tuple[dict, Package]],
         owned_by: Tuple[int, int]) -> None:
    """Write the files of a generation into a new directory and make them durable."""
    os.mkdir(directory, 0o700)
    made = [directory]

    def write(path: str, blocks: Iterable[bytes]) -> None:
        missing = []
        parent = os.path.dirname(path)
        while not os.path.isdir(parent):
            missing.append(parent)
            parent = os.path.dirname(parent)
        for parent in reversed(missing):
            os.mkdir(parent, 0o700)
            made.append(parent)
        _write(path, blocks, owned_by)

    for _, package in packages:
        formspackage.copy(package, os.path.join(directory, package.directory), write)
    write(os.path.join(directory, "inventory.json"), [formsjson.dump(inventory)])
    write(os.path.join(directory, "policy.json"), [formsjson.dump(policy)])
    for parent in reversed(made):
        os.chown(parent, *owned_by)
        os.chmod(parent, _DIRECTORY)
        sync_directory(parent)


def _write(path: str, blocks: Iterable[bytes], owned_by: Tuple[int, int]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with open(fd, "wb") as out:
        for block in blocks:
            out.write(block)
        out.flush()
        os.fchown(out.fileno(), *owned_by)
        os.fchmod(out.fileno(), _FILE)
        os.fsync(out.fileno())


def sync_directory(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def summary(policy: List[dict]) -> Dict[str, int]:
    """How many packages of a generation have each state."""
    counts = {"active": 0, "history": 0, "revoked": 0}
    for item in policy:
        counts[item["state"]] += 1
    return counts

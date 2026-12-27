# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""One native form package: read it from a directory or an archive, check it
and write a verified copy.

The supplied manifest describes the files and their digests. Nothing in it is
executed or interpreted here apart from strict JSON. An archive is never handed
to an extractor: this module reads the entries one by one, accepts only the
names that a package can have and only regular files, and writes them itself
into a new private directory. Links, devices, absolute paths, `..`, special
modes and archives that expand without end therefore have no way in.
"""

import hashlib
import io
import os
import re
import stat
import tarfile
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from . import formsjson
from .formsjson import FormsError

MANIFEST = "manifest.json"
#: Limits of the specification (docs/native-forms/spec/README.md).
MAX_FILE = 16 * 1024 * 1024
MAX_PACKAGE = 64 * 1024 * 1024
MAX_FILES = 256 + 1
#: What an archive may add to its content: headers and padding of every entry.
ARCHIVE_OVERHEAD = 4 * 1024 * 1024
_CHUNK = 1024 * 1024
#: Every name a package can contain. The manifest schema has the same rule.
FILE_NAME = re.compile(r"manifest\.json|LICENSE\.md|NOTICE\.md|"
                       r"assets/[A-Za-z0-9][A-Za-z0-9_.-]*(/[A-Za-z0-9][A-Za-z0-9_.-]*){0,3}", re.ASCII)
_ARCHIVES = (".tar", ".tar.gz", ".tgz", ".zip")


@dataclass(frozen=True)
class Package:
    """A package whose files were compared with its own manifest."""
    path: str
    id: str
    release: str
    edition: str
    title: str
    language: str
    digest: str
    operations: Tuple[str, ...]
    #: Historical sources that the package asks for, and the one it stores records in or continues.
    sources: Tuple[str, ...]
    #: What the form wants to take over: addresses of CARLOS, and names under which screens call a form.
    addresses: Tuple[str, ...]
    names: Tuple[str, ...]
    #: Settings of the site and of the signed-in user that it reads.
    settings: Tuple[str, ...]
    stores_in: Optional[str]
    backend: str
    size: int
    standard: str
    license: str
    files: Dict[str, str] = field(repr=False, compare=False, default_factory=dict)

    def summary(self) -> str:
        """What the package declares and brings with it, shown before installation."""
        images = sum(name.lower().endswith((".jpg", ".jpeg", ".png")) for name in self.files)
        pdfs = sum(name.lower().endswith(".pdf") for name in self.files)
        return f"{self.standard}  images: {images}  PDFs: {pdfs}  licence: {self.license}"

    @property
    def directory(self) -> str:
        """Place of the package inside a generation."""
        return directory_of(self.id, self.release, self.digest)


def directory_of(form: str, release: str, digest: str) -> str:
    return f"packages/{form}/{release}-{digest[:12]}"


def is_archive(path: str) -> bool:
    return path.lower().endswith(_ARCHIVES)


def load(directory: str, schemas: formsjson.Schemas, expected: Optional[str] = None) -> Package:
    """Check a package directory completely: file set, sizes, digests, links, manifest.

    `expected` is the manifest digest that a policy approved.
    """
    names = _list(directory)
    if MANIFEST not in names:
        raise FormsError(f"{directory} is not a form package: it has no {MANIFEST}")
    manifest_bytes = _read(directory, MANIFEST)
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    if expected is not None and digest != expected:
        raise FormsError(f"{directory}: {MANIFEST} is not the approved one "
                         f"(sha256 {digest}, approved {expected})")
    manifest = formsjson.parse(manifest_bytes, MANIFEST)
    schemas.check(manifest, "manifest", f"{directory}/{MANIFEST}")
    # The installed schema recognizes the supported engines. Only a missing
    # declaration has the historical v1 meaning.
    standard = manifest.get("formStandard")
    label = (f"{standard['type']} {standard['version']}" if standard is not None
             else "carlos-modular 1.0.0 (implicit)")
    listed = manifest["sha256"]
    missing, extra = sorted(listed.keys() - names), sorted(names - listed.keys() - {MANIFEST})
    if missing or extra:
        raise FormsError(f"{directory}: the files are not exactly those of the manifest"
                         + (f"; missing: {_some(missing)}" if missing else "")
                         + (f"; not listed: {_some(extra)}" if extra else ""))
    if manifest["questionnaire"] not in listed:
        raise FormsError(f"{directory}: the manifest does not list its questionnaire")
    total, parts = len(manifest_bytes), {}
    for name in sorted(listed):
        size, actual, data = _digest(directory, name, keep=bool(_COMPANION.fullmatch(name)))
        total += size
        if total > MAX_PACKAGE:
            raise FormsError(f"{directory}: larger than {MAX_PACKAGE >> 20} MiB")
        if actual != listed[name]:
            raise FormsError(f"{directory}: {name} does not have the digest that the manifest lists")
        if data is not None:
            parts[name] = formsjson.parse(data, name)
    storage = _member(parts.get("assets/storage.json"), "", dict)
    aliases = _member(parts.get(_REGISTRATION), "aliases", dict)
    sources, addresses, names = _sources(parts), _addresses(aliases), _names(aliases)
    for definition, values in (("id", sources), ("address", addresses)):
        for value in values:
            schemas.check(value, "common", f"{directory}: {value!a}", definition)
    for name in names:
        if formsjson.printable(name) != name:
            raise FormsError(f"{directory}: the name {name!a} has a character that cannot be shown")
    stores_in = _member(storage, "source", str) or None
    return Package(path=directory, id=manifest["id"], release=manifest["release"], edition=manifest["edition"],
                   standard=formsjson.printable(label), license=formsjson.printable(manifest["license"]),
                   title=formsjson.printable(manifest["title"]), language=manifest["language"], digest=digest,
                   operations=tuple(sorted(manifest["requires"]["operations"])),
                   sources=sources, addresses=addresses, names=names,
                   settings=tuple(sorted(manifest["requires"].get("settings", ()))), stores_in=stores_in,
                   backend=_member(storage, "backend", str), size=total, files={**listed, MANIFEST: digest})


#: The parts that can name a historical source, of the form and of each alternate presentation.
_COMPANION = re.compile(r"assets/([^/]+/)?(storage|registration|behaviour)\.json", re.ASCII)
_REGISTRATION = "assets/registration.json"


def _sources(parts: Dict[str, object]) -> Tuple[str, ...]:
    """Every place where the specification lets a package name a historical
    source. The application's verifier checks these files completely and
    refuses a source without a grant; this list only tells the operator
    beforehand which grants the package needs."""
    wanted = []
    for part in parts.values():
        wanted.append(_member(part, "source", str))
        wanted += _member(_member(part, "history", dict), "sources", list)
        for use in _member(part, "operations", dict).values():
            if _member(use, "operation", str).startswith("form."):
                wanted.append(_member(_member(use, "input", dict), "source", str))
    return tuple(sorted({key for key in wanted if isinstance(key, str) and key}))


def _addresses(aliases: dict) -> Tuple[str, ...]:
    """The original addresses of the form. An alternate presentation answers none of its own."""
    return tuple(sorted({_member(alias, "path", str) for alias in _member(aliases, "paths", list)} - {""}))


def _names(aliases: dict) -> Tuple[str, ...]:
    """The original names of the form and its form classes."""
    names = _member(aliases, "names", list) + _member(aliases, "classes", list)
    return tuple(sorted({name for name in names if isinstance(name, str) and name}))


def _member(value, key: str, kind: type):
    """`value[key]` (or `value` itself for an empty key) if it has the expected
    type, otherwise an empty value of that type."""
    found = value if not key else value.get(key) if isinstance(value, dict) else None
    return found if isinstance(found, kind) else kind()


def _some(names: List[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


# --- directories -------------------------------------------------------------

def _list(directory: str) -> set:
    """Relative names of all files. Anything that is not a plain file or directory is refused."""
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise FormsError(f"{directory} is not a directory or a package archive ({', '.join(_ARCHIVES)})")
        found, pending = set(), [""]
        while pending:
            parent = pending.pop()
            with os.scandir(os.path.join(directory, parent)) as entries:
                for entry in entries:
                    name = parent + entry.name
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        # A package has assets and up to three levels below it.
                        if name.count("/") > 3 or name.split("/")[0] != "assets":
                            raise FormsError(f"{directory}: a package has no directory {name!r}")
                        pending.append(name + "/")
                        continue
                    _check_entry(directory, name, info)
                    found.add(name)
                    if len(found) > MAX_FILES:
                        raise FormsError(f"{directory}: more than {MAX_FILES} files")
        return found
    except OSError as exc:
        raise FormsError(f"cannot read {directory}: {exc.strerror}") from None


def _check_entry(directory: str, name: str, info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise FormsError(f"{directory}: {name!r} is not a regular file (links and devices are refused)")
    if info.st_nlink != 1:
        raise FormsError(f"{directory}: {name!r} is a hard link; make a plain copy of the package first")
    if info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_IWOTH):
        raise FormsError(f"{directory}: {name!r} has an unsafe mode ({stat.S_IMODE(info.st_mode):04o}); "
                         "anyone on this host could have changed it")
    if not FILE_NAME.fullmatch(name):
        raise FormsError(f"{directory}: {name!r} is not a name that a package can contain")
    if info.st_size > MAX_FILE:
        raise FormsError(f"{directory}: {name} is larger than {MAX_FILE >> 20} MiB")


def _blocks(directory: str, name: str) -> Iterator[bytes]:
    """Content of a listed file. The size limit holds for what is read, so a
    file that grows after the listing does not get past it."""
    try:
        fd = os.open(os.path.join(directory, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        with open(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise FormsError(f"{directory}: {name} is not a regular file")
            size = 0
            while block := stream.read(_CHUNK):
                size += len(block)
                if size > MAX_FILE:
                    raise FormsError(f"{directory}: {name} is larger than {MAX_FILE >> 20} MiB")
                yield block
    except OSError as exc:
        raise FormsError(f"cannot read {directory}/{name}: {exc.strerror}") from None


def _read(directory: str, name: str) -> bytes:
    return b"".join(_blocks(directory, name))


def _digest(directory: str, name: str, keep: bool) -> Tuple[int, str, Optional[bytes]]:
    digest, size, kept = hashlib.sha256(), 0, []
    for block in _blocks(directory, name):
        digest.update(block)
        size += len(block)
        if keep:
            kept.append(block)
    return size, digest.hexdigest(), b"".join(kept) if keep else None


def copy(package: Package, target: str, write) -> None:
    """Copy a checked package with `write(path, blocks)`.

    The digest is taken again from the bytes that are copied, so a source that
    changes between the check and the copy cannot get in.
    """
    for name in sorted(package.files):
        digest = hashlib.sha256()

        def blocks(name=name, digest=digest):
            for block in _blocks(package.path, name):
                digest.update(block)
                yield block

        write(os.path.join(target, name), blocks())
        if digest.hexdigest() != package.files[name]:
            raise FormsError(f"{package.path}: {name} changed while it was copied")


# --- archives ----------------------------------------------------------------

class _Bounded(io.RawIOBase):
    """Reads at most `limit` bytes from a decompressor, then refuses. The limit
    covers tar headers as well, which tarfile reads into memory."""

    def __init__(self, stream, limit: int):
        super().__init__()
        self._stream, self._left = stream, limit

    def readable(self):
        return True

    def read(self, size=-1):
        block = self._stream.read(self._left + 1 if size is None or size < 0 else size)
        self._left -= len(block)
        if self._left < 0:
            raise FormsError(f"the archive expands to more than {MAX_PACKAGE >> 20} MiB")
        return block


def unpack(archive: str, target: str) -> str:
    """Write the package inside `archive` below the empty private directory
    `target` and return the package directory."""
    if os.path.getsize(archive) > MAX_PACKAGE + ARCHIVE_OVERHEAD:
        raise FormsError(f"{archive} is larger than {MAX_PACKAGE >> 20} MiB")
    entries = _zip_entries if archive.lower().endswith(".zip") else _tar_entries
    seen: Dict[str, None] = {}
    top, total = None, 0
    try:
        for name, stream in entries(archive):
            prefix, inner = _split(archive, name)
            if top is None:
                top = prefix
            if prefix != top:
                raise FormsError(f"{archive} holds more than one directory; an archive holds one package")
            if inner in seen:
                raise FormsError(f"{archive} holds {inner} twice")
            seen[inner] = None
            if len(seen) > MAX_FILES:
                raise FormsError(f"{archive} holds more than {MAX_FILES} files")
            path = os.path.join(target, inner)
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            size = 0
            with open(fd, "wb") as out:
                while block := stream.read(_CHUNK):
                    size, total = size + len(block), total + len(block)
                    if size > MAX_FILE:
                        raise FormsError(f"{archive}: {inner} is larger than {MAX_FILE >> 20} MiB")
                    if total > MAX_PACKAGE:
                        raise FormsError(f"{archive} expands to more than {MAX_PACKAGE >> 20} MiB")
                    out.write(block)
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
            ValueError, OSError) as exc:
        # RuntimeError: an encrypted zip entry
        raise FormsError(f"{archive} is not a readable package archive ({type(exc).__name__})") from None
    if not seen:
        raise FormsError(f"{archive} is empty")
    return target


def _split(archive: str, name: str) -> Tuple[str, str]:
    """Separate an optional directory around the package from the package's own name."""
    if FILE_NAME.fullmatch(name):
        return "", name
    prefix, _, inner = name.partition("/")
    if FILE_NAME.fullmatch(inner) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", prefix, re.ASCII):
        return prefix, inner
    raise FormsError(f"{archive}: {name[:120]!r} is not a name that a package can contain")


def _tar_entries(archive: str):
    with open(archive, "rb") as raw:
        if archive.lower().endswith(".tar"):
            source = raw
        else:
            import gzip
            source = gzip.GzipFile(fileobj=raw)
        bounded = _Bounded(source, MAX_PACKAGE + ARCHIVE_OVERHEAD)
        with tarfile.open(fileobj=bounded, mode="r|") as tar:
            for member in tar:
                if member.isdir():
                    continue
                if not member.isreg() or member.issparse():
                    raise FormsError(f"{archive}: {member.name[:120]!r} is not a regular file "
                                     "(links and devices are refused)")
                yield member.name.removeprefix("./"), tar.extractfile(member)


def _zip_entries(archive: str):
    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            if info.is_dir():
                continue
            kind = stat.S_IFMT(info.external_attr >> 16)
            if kind not in (0, stat.S_IFREG):
                raise FormsError(f"{archive}: {info.filename[:120]!r} is not a regular file "
                                 "(links and devices are refused)")
            with bundle.open(info) as stream:
                yield info.filename, stream

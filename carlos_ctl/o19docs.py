# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Documents phase (P5) of the OSCAR 19 importer (experimental).

Restores the clinic's OscarDocument tree into the deb layout
(/var/lib/carlos-emr/CarlosDocument/carlos/…), renames the O19 context
directory, relocates HRM reports flat under document/ (refusing when two
HRMDocument rows would reach the same basename by different paths) and
rewrites their absolute paths, then reconciles document and eForm references.
An explicit sign-off permits a PDF notice for a chart attachment absent
from the source archive. A second, separate sign-off carries an eForm whose
image, script or stylesheet is absent from it, without creating a stand-in
file. Other missing referenced files block the import. Orphan
files are report-only; derived cache directories (`document_cache`, …)
are skipped with a report line and never migrated. Finally the
`o19_archive` schema is exported as CSV into the root-only import state
directory (`.../o19-import/o19-archive-export/`), NOT into the documents
tree -- that tree is owned by the service account, and this export is the
clinic's readable copy of records that became archive-only.
"""

import contextlib
import csv
import errno
import hashlib
import html as html_module
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.parse
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import o19bundle, o19digest, o19etl, o19manifest
from .util import STATE, die, log, run, sql_escape, warn

DOCUMENTS_ROOT = os.path.join(STATE, "CarlosDocument")
TARGET_CTX = "carlos"
MISSING_DOCUMENTS_ACCEPT = "missing-source-documents"
# Separate from the document sign-off: a chart attachment is a patient record
# and gets a notice a reader can open; an eForm asset is part of a template
# and gets no stand-in at all. Accepting one must never accept the other.
MISSING_EFORM_ASSETS_ACCEPT = "missing-eform-assets"
# Files at the top level of the documents archive, BESIDE the context
# directory rather than inside it (a clinic's `file list.txt`, a checksum
# list, a README). They are not part of any OSCAR document tree, so with
# this sign-off they are named in the private details file, warned about
# and left out of the restore; without it the archive is refused.
LOOSE_ARCHIVE_FILES_ACCEPT = "loose-document-files"
DOCUMENT_PREFLIGHT_DETAILS = "preflight-documents-details.txt"
PLACEHOLDER_PREFIX = "o19-source-unavailable-"

# derived caches are regenerated on demand by the application
# (NioFileManagerImpl) — never migrated, never a reconciliation failure.
CACHE_DIR_NAMES = {"document_cache", ".o19-incoming"}

# eForm image references: the literal ${oscar_image_path} placeholder and
# the URL-encoded spellings CARLOS also honours ($%7B...%7D, %24%7B...%7D)
IMAGE_TOKEN_RE = re.compile(
    r"(?:\$\{|\$%7[Bb]|%24%7[Bb])oscar_image_path(?:\}|%7[Dd])")

# Browser comments make no request. Script bodies can construct a request
# dynamically (for example consult_sig_ + provider + '.png'); a bare prefix
# inside their source is not a filename. Keep these regions out of the static
# asset inventory instead of asking operators to create fake files.
HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)
SCRIPT_ELEMENT_RE = re.compile(
    r"<script\b(?:\"[^\"]*\"|'[^']*'|[^'\">])*>(?P<body>.*?)(?:</script\s*>|$)",
    re.IGNORECASE | re.DOTALL)

# an OscarDocument context directory is a plain directory basename; the
# name is interpolated into SQL (HRM path rewrite) and into filesystem
# paths, so anything else is refused outright
CONTEXT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def _sql_str(value: str) -> str:
    """SQL string-literal escaping; see util.sql_escape for the reasoning."""
    return sql_escape(value)


def contained(root: str, relative: str) -> bool:
    """True if root/relative resolves (symlinks followed) to a path inside
    root — the guard that keeps a document row or an eForm image reference
    from pointing reconciliation at an unrelated host file."""
    if "\0" in relative:
        # a decoded batch value can carry NUL; realpath would raise, and
        # no file is ever named so
        return False
    root_real = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root, relative))
    return full == root_real or full.startswith(root_real + os.sep)


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------

def _top_level(entries: List[Tuple[str, str]]) -> Tuple[Set[str], List[str]]:
    """(top-level directory names, loose top-level file names) of a
    documents tar, from `(type_letter, member_name)` pairs.

    The type letter is what tells the context directory's OWN entry from
    a loose file. Python's `tarfile` strips the trailing slash from a
    directory member, so the entry `tar -C /var/lib/OscarDocument -czf …
    oscar` writes for the context arrives as the bare name `oscar` --
    indistinguishable by name from a stray top-level file. Classifying
    by name alone refused every tar built with the documented command
    (P5 died after P0-P4 had already mutated the target)."""
    tops = set()
    loose = []
    for kind, name in entries:
        # only a literal "./" prefix is cosmetic; anything else (".." or
        # an absolute name) must surface as a bad context name below
        if name.startswith("./"):
            name = name[2:]
        if not name or name == ".":
            # the archive root itself (`tar -C dir -czf x .`): not a
            # member, creates nothing
            continue
        head, _slash, rest = name.partition("/")
        if rest or kind == o19bundle.TAR_TYPE_DIR:
            tops.add(head)
        else:
            loose.append(name)
    return tops, loose


def loose_top_level_files(entries: List[Tuple[str, str]]) -> List[str]:
    """Plain files at the top level of a documents tar, beside its context
    directory rather than inside it (`./file list.txt`, not
    `oscar/file list.txt`), without any `./` prefix. Their names can carry
    a patient's: they belong in a root-only details file, never in the
    shareable report or on the console."""
    return _top_level(entries)[1]


def detect_context_dir(entries: List[Tuple[str, str]],
                       allow_loose: bool = False) -> str:
    """The single top-level directory of the documents tar, from
    `(type_letter, member_name)` pairs as `o19bundle.read_tar_entries`
    returns them; anything else is a hard error (two contexts, or loose
    files, means the tar was not made per the documented command).

    `allow_loose` is the `--accept loose-document-files` sign-off: loose
    top-level files are then tolerated (the caller reports them and never
    restores them). It never relaxes the one-context rule, and a loose
    file that shares the context directory's name is still refused --
    extraction could not hold both."""
    tops, loose = _top_level(entries)
    if loose and not allow_loose:
        raise ValueError(
            "documents tar carries {0} loose top-level file(s) {1} — expected "
            "a single context directory (tar -C /var/lib/OscarDocument "
            "-czf … <context-dir>). Rebuild the tar from the context "
            "directory, or sign off with --accept {2} to leave them out of "
            "the restore".format(len(loose), loose[:5],
                                 LOOSE_ARCHIVE_FILES_ACCEPT))
    if len(tops) != 1:
        raise ValueError(
            "documents tar must hold exactly ONE top-level context "
            "directory, found {0}: {1}".format(len(tops), sorted(tops)))
    ctx = tops.pop()
    if not CONTEXT_NAME_RE.match(ctx):
        raise ValueError(
            "context directory name {0!r} is not a plain directory name "
            "(letters, digits, '_', '.', '-' only)".format(ctx))
    if ctx in loose:
        raise ValueError(
            "documents tar carries a top-level file and the context "
            "directory under the same name {0!r}".format(ctx))
    return ctx


def read_documents_archive(path: str, allow_loose: bool = False
                           ) -> Tuple[List[Tuple[str, str, int]], str]:
    """Read and validate the same archive inventory for assessment and restore.
    `allow_loose`: see `detect_context_dir`."""
    entries = o19bundle.read_tar_entries(path, path.endswith(".gz"))
    typed = [(kind, name) for kind, name, _ in entries]
    o19bundle.validate_tar_members(typed, allow_dirs=True)
    return entries, detect_context_dir(typed, allow_loose)


def loose_files_allowed(ctx) -> bool:
    """Whether this run carries the `--accept loose-document-files` sign-off."""
    return LOOSE_ARCHIVE_FILES_ACCEPT in (ctx.get("accepted") or ())


def loose_entry_files(entries: List[Tuple[str, str, int]]) -> List[str]:
    """`loose_top_level_files` over `read_tar_entries` triples."""
    return loose_top_level_files([(kind, name) for kind, name, _ in entries])


HRM_INCOMING_DIR = "hrm"


def hrm_basename_twins_sql(schema: str, table: str = "HRMDocument", report_file: str = "reportFile") -> str:
    """Basenames that two HRMDocument rows reach through DIFFERENT paths
    (re-sent reports land in dated directories under hrm/sftp_downloads
    and may repeat a name): the basename rewrite would point both rows
    at one file, so the import refuses before rewriting anything."""
    # The Linux document directory compares exact filename bytes. Return UTF-8
    # bytes as well, including when the source column uses a legacy charset.
    path = "REPLACE(CONVERT({0} USING utf8mb4), '\\\\', '/')".format(report_file)
    return ("SELECT BINARY SUBSTRING_INDEX({0}, '/', -1) AS b, COUNT(DISTINCT BINARY {0}) AS paths "
            "FROM {1}.{2} WHERE {3} IS NOT NULL AND BINARY {3} <> '' "
            "GROUP BY b HAVING paths > 1 ORDER BY b"
            .format(path, o19etl.ident(schema), o19etl.ident(table), report_file))


def source_hrm_basename_problems(query, src, table, dst):
    """Account for the target column charset before comparing filesystem paths."""
    metadata = query("SELECT CHARACTER_SET_NAME FROM information_schema.COLUMNS "
                     "WHERE TABLE_SCHEMA = '{0}' AND TABLE_NAME = 'HRMDocument' AND COLUMN_NAME = 'reportFile'"
                     .format(sql_escape(dst)))
    if (len(metadata) != 1 or len(metadata[0]) != 1
            or not re.fullmatch(r"[A-Za-z0-9_]+", metadata[0][0] or "")):
        return ["Cannot check HRM filename collisions without the target HRMDocument.reportFile character set."]
    expr = "CONVERT(reportFile USING {0})".format(metadata[0][0])
    return ["HRM report {0!r}: {1} distinct source paths would share this filename in document/".format(name, count)
            for name, count in query(hrm_basename_twins_sql(src, table, expr))]


def hrm_rewrite_sql(dst_schema: str,
                    new_root: str = DOCUMENTS_ROOT) -> Tuple[str, str]:
    """(update_sql, select_sql): point every HRMDocument.reportFile at
    the report's basename inside the CARLOS DOCUMENT_DIR.

    CARLOS's HRMReportParser only trusts an absolute reportFile that
    exists INSIDE DOCUMENT_DIR (anything else is re-resolved relative to
    it), so the O19 absolute path — whatever context or OMD_hrm directory
    it named — must become <documents>/carlos/document/<basename>, and
    run_docs moves the report files there. Idempotent: rewriting an
    already-rewritten path yields the same path."""
    doc_dir = os.path.join(new_root, TARGET_CTX, "document") + "/"
    where = "reportFile IS NOT NULL AND BINARY reportFile <> ''"
    # a Windows-era path (backslashes) yields its basename too
    update = ("UPDATE `{0}`.HRMDocument SET reportFile = CONCAT('{1}', "
              "SUBSTRING_INDEX(REPLACE(reportFile, '\\\\', '/'), '/', -1)) "
              "WHERE {2}".format(dst_schema, _sql_str(doc_dir), where))
    select = ("SELECT id, reportFile FROM `{0}`.HRMDocument WHERE {1}"
              .format(dst_schema, where))
    return update, select


def served_name(value: str) -> str:
    """The filename CARLOS actually serves for a stored path.

    `document.docfilename` and `HRMDocument.reportFile` both reach the
    application as a NAME inside DOCUMENT_DIR, but a clinic's rows carry
    whatever OSCAR 19 stored -- including `sub/report.pdf` and, from a
    Windows-era install, `sub\\report.pdf`. `hrm_rewrite_sql` reduces the
    HRM side to its basename with SUBSTRING_INDEX over both separators;
    anything compared against it must be reduced the same way, or a
    document row claiming `sub/report.pdf` fails to match the HRM report
    `report.pdf` it really does collide with, and the collision guard
    that is supposed to keep one patient's chart out of another's
    hospital report simply misses."""
    return value.replace("\\", "/").rsplit("/", 1)[-1]


def classify_hrm_files(rows: List[Tuple[str, str]],
                       doc_dir: str,
                       claimed: Optional[Set[str]] = None) -> List[str]:
    """rows = (hrm id, reportFile after the rewrite). Every report must be
    a real, non-empty, non-symlink file inside DOCUMENT_DIR.

    `claimed` is every docfilename the `document` rows answer to. An HRM
    basename in it is a MISSING report whatever sits at that path: the
    file there is the document row's. relocate_hrm_reports refuses to
    move a report whose name a document row claims, so a report of that
    name reaching this check can only mean its file was never in the
    tar -- and asking "is there a file of that name" would then answer
    yes for another patient's scanned chart, and CARLOS would serve it
    as this patient's hospital report."""
    problems = []
    doc_real = os.path.realpath(doc_dir)
    taken = {served_name(c) for c in (claimed or set())}
    for hrm_id, report in rows:
        name = served_name(report)
        path = os.path.join(doc_dir, name)
        if os.path.isabs(report):
            real = os.path.realpath(report)
            inside = (real == os.path.join(doc_real, name)
                      and os.path.dirname(real) == doc_real)
        else:
            inside = contained(doc_dir, report)
        if not name or not inside:
            problems.append("HRMDocument {0}: {1} (path escapes the "
                            "document directory)".format(hrm_id, report))
        elif name in taken:
            problems.append("HRMDocument {0}: {1} (the file of that name "
                            "belongs to a document row; the report itself "
                            "was not delivered)".format(hrm_id, name))
        elif os.path.islink(path) or not os.path.isfile(path):
            problems.append("HRMDocument {0}: {1}".format(hrm_id, name))
        elif os.path.getsize(path) == 0:
            problems.append("HRMDocument {0}: {1} (zero bytes)".format(
                hrm_id, name))
    return problems


def unescape_batch_field(value: str) -> str:
    """Undo the mariadb batch-mode (-B) escaping of a field value. Applied
    once, by o19import.batch_rows, to every value the client returns;
    the phases receive decoded values and must not decode again."""
    out = []
    i = 0
    n = len(value)
    while i < n:
        c = value[i]
        if c == "\\" and i + 1 < n:
            nxt = value[i + 1]
            mapped = {"n": "\n", "t": "\t", "\\": "\\", "0": "\0"}.get(nxt)
            if mapped is not None:
                out.append(mapped)
                i += 2
                continue
        out.append(c)
        i += 1
    return "".join(out)


def image_refs(form_html: str) -> List[str]:
    """The imagefile values the browser would send for every
    ${oscar_image_path} reference in the HTML: the whole attribute value
    after the token (a quoted value may carry spaces — `my scan[1].png`
    is a real form), HTML entities decoded, the `#fragment` dropped,
    anything after `&` (a second query parameter) cut, percent-encoding
    undone — what the servlet reads as `imagefile`.

    Decoded as a QUERY PARAMETER (`unquote_plus`), because that is what
    `${oscar_image_path}` expands to (`/eform/displayImage?imagefile=`)
    and `request.getParameter` form-decodes it: a literal `+` is a
    space, `%2B` is a plus. Plain `unquote` left `+` alone, so a form
    written `consent+form.png` for the asset `consent form.png` was a
    blocking "missing image asset" that CARLOS would in fact serve, and
    an asset literally named `logo+.png` passed while CARLOS 404s it."""
    refs = set()
    nonstatic = [(m.start(), m.end()) for m in HTML_COMMENT_RE.finditer(form_html)]
    # The opening <script> tag can itself request a static asset via src=.
    # Ignore only the body, where strings may be constructed at runtime.
    nonstatic.extend((m.start("body"), m.end("body"))
                     for m in SCRIPT_ELEMENT_RE.finditer(form_html))
    for m in IMAGE_TOKEN_RE.finditer(form_html):
        if any(start <= m.start() < end for start, end in nonstatic):
            continue
        start = m.end()
        quote = form_html[m.start() - 1] if m.start() > 0 else ""
        if quote in ("\"", "'"):
            end = form_html.find(quote, start)
        else:
            quote = ""
            end = -1
        if end < 0:
            # unquoted: up to whitespace, a quote, a tag end or the closing
            # parenthesis of a CSS url(...) wrapper
            # ')' ends a CSS url(...) wrapper, but is legitimate in a
            # filename: only treat it as a terminator inside such a
            # wrapper. CSS keywords are case-insensitive and whitespace
            # is allowed on both sides of the parenthesis, so `URL(` and
            # `url ( ` are the same wrapper as `url(`.
            wrapper = re.search(r"(?i)\burl\s*\(\s*$", form_html[:m.start()])
            stop = (r"[^\s\"'()<>]*" if wrapper
                    else r"[^\s\"'<>]*")
            tail = re.match(stop, form_html[start:])
            value = tail.group(0) if tail else ""
        else:
            value = form_html[start:end]
        value = html_module.unescape(value)
        value = value.split("#", 1)[0].split("&", 1)[0]
        value = urllib.parse.unquote_plus(value)
        if value:
            refs.add(value)
    return sorted(refs)


def document_name_problem(filename: str) -> Optional[str]:
    """Why a stored filename cannot name a flat CARLOS document."""
    if os.path.isabs(filename) or "\0" in filename or ".." in filename.split("/"):
        return "path escapes the document directory"
    if "/" in filename or "\\" in filename:
        return "names a subdirectory — CARLOS serves document/ flat and opens the basename only"
    if filename.startswith("."):
        return "a leading dot is refused by CARLOS's filename validation"
    if not filename.strip():
        return "blank filename"
    return None


def classify_document_files(rows: List[Tuple[str, str]],
                            doc_dir: str) -> Tuple[List[str], List[str]]:
    """rows = (document_no, docfilename). Returns (missing, empty):
    filenames whose file is absent, and whose file exists but is empty."""
    missing, empty = [], []
    for doc_no, filename in rows:
        if not filename:
            continue
        reason = document_name_problem(filename)
        if not contained(doc_dir, filename):
            reason = "path escapes the document directory"
        if reason:
            missing.append("document {0}: {1} ({2})".format(doc_no, filename, reason))
            continue
        path = os.path.join(doc_dir, filename)
        if os.path.islink(path):
            # the extracted tree carries no links (tar member types are
            # refused); a link here is foreign and is never a document
            missing.append("document {0}: {1} (symlink refused)".format(
                doc_no, filename))
        elif not os.path.isfile(path):
            missing.append("document {0}: {1}".format(doc_no, filename))
        elif os.path.getsize(path) == 0:
            empty.append("document {0}: {1} (zero bytes)".format(
                doc_no, filename))
    return missing, empty


def find_orphans(doc_dir: str, known: set,
                 cap: int = 50) -> Tuple[int, List[str]]:
    """(total, sample): how many files under doc_dir no row references,
    and the first `cap` of them by name. The count is not capped — it is
    the figure the report states, and a capped one would understate what
    the clinic is carrying."""
    total = 0
    sample: List[str] = []
    if not os.path.isdir(doc_dir):
        return 0, sample
    for name in sorted(os.listdir(doc_dir)):
        if os.path.isfile(os.path.join(doc_dir, name)) \
                and name not in known:
            total += 1
            if len(sample) < cap:
                sample.append(name)
    return total, sample


# --------------------------------------------------------------------------
# filesystem operations
# --------------------------------------------------------------------------

def _same_file(src: str, dst_fd: int, name: str) -> bool:
    """A plain file already at its destination with identical content —
    what an interrupted merge leaves behind.

    The destination is opened THROUGH `dst_fd` with `O_NOFOLLOW`, never by
    path: this decides whether a file is left in place, and reading a
    different file than the one the merge would keep is how a race turns
    "identical, skip it" into a lie."""
    if not os.path.isfile(src) or os.path.islink(src):
        return False
    try:
        # O_NONBLOCK because a FIFO left at a destination path makes a
        # plain O_RDONLY open BLOCK until someone opens the write end --
        # forever, in a root-run import, before the fstat below can
        # reject it. Verified: the open never returns without this.
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                     dir_fd=dst_fd)
    except OSError:
        # ELOOP (a symlink), ENOENT, or a directory: not an identical file
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        if os.path.getsize(src) != os.fstat(fd).st_size:
            return False
        digest = hashlib.sha256()
        with os.fdopen(os.dup(fd), "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    finally:
        os.close(fd)
    return _sha256(src) == digest.hexdigest()


def _fd_dir(dst_fd: int) -> str:
    """A path naming the OPEN directory `dst_fd` refers to.

    `/proc/self/fd/N` resolves to the inode the descriptor holds, not to
    the name it was reached by, so it stays correct even if every
    component of the original path is swapped afterwards. It is the only
    way to hand an open directory to `tempfile`/`shutil`, which take
    paths and have no `dir_fd`.

    Refused outright rather than silently degraded to a path when /proc
    is not mounted: falling back would reintroduce exactly the race this
    exists to close, on the one deployment odd enough to warrant it."""
    path = "/proc/self/fd/{0}".format(dst_fd)
    if not os.path.isdir(path):
        die("cannot resolve an open directory through /proc "
            "({0}); the documents merge needs /proc mounted to move "
            "files without following a symlink".format(path))
    return path


def _move_into_place(src: str, dst_fd: int, name: str) -> None:
    """Move `src` to `name` inside the directory `dst_fd` names.

    `shutil.move` calls `os.path.isdir(dst)` internally, and that
    FOLLOWS a symlink: a directory symlink planted at the destination
    between the caller's check and the move sends a root-owned subtree of
    patient documents wherever it points. The destination tree is
    writable by the service account, so the planter does not need root.

    `os.rename` follows nothing AT THE FINAL COMPONENT -- it replaces a
    symlink rather than walking through it, and refuses outright
    (ENOTDIR) when the source is a directory and the destination is not
    one. But it does resolve every ANCESTOR, so a path-based rename is
    still divertible by swapping a parent directory that was checked a
    moment earlier (demonstrated: a document lands outside the tree).
    Hence the descriptor: a caller that opened each level with
    `O_NOFOLLOW` holds the inode, and renaming relative to it cannot be
    redirected by any later swap of the names above it.

    The cross-device fallback stages through a `mkstemp`/`mkdtemp` name
    inside that same open directory, which cannot be pre-planted because
    the kernel picks it, and lands it with the same descriptor-relative
    rename."""
    try:
        os.rename(src, name, dst_dir_fd=dst_fd)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    parent = _fd_dir(dst_fd)
    if os.path.isdir(src) and not os.path.islink(src):
        staging = tempfile.mkdtemp(prefix=".o19-incoming-", dir=parent)
        # copytree wants to create the destination itself
        os.rmdir(staging)
        shutil.copytree(src, staging, symlinks=True)
        os.rename(os.path.basename(staging), name,
                  src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
        shutil.rmtree(src)
    else:
        fd, staging = tempfile.mkstemp(prefix=".o19-incoming-", dir=parent)
        os.close(fd)
        shutil.copy2(src, staging)
        os.rename(os.path.basename(staging), name,
                  src_dir_fd=dst_fd, dst_dir_fd=dst_fd)
        os.unlink(src)


def _merge_entry(src: str, dst: str, resume: bool = False,
                 dst_fd: Optional[int] = None) -> int:
    """Move src into dst's place, merging directory into directory.
    Returns the number of leaf entries moved. Any file-level collision is
    fatal: the target must be a stock deploy (whose skeleton holds
    directories only, nested — eform/images, incomingdocs/1/Fax, ...).
    On a resume of an interrupted merge an identical file already in
    place is dropped from the source instead.

    `dst_fd` is an open descriptor for the directory CONTAINING `dst`,
    and every destination operation goes through it. `dst` itself is
    carried only to name the path in a refusal.

    Descending by descriptor is what makes the walk race-free. Checking
    each level with `lstat` and then acting by path leaves a window: the
    directory that passed the check a moment ago can be moved aside and a
    symlink put in its place, and the rename of a DESCENDANT then
    resolves through it -- the parent's own check never sees it, because
    the swap happens after. A descriptor names the inode, so once each
    level is opened `O_NOFOLLOW` no later rename of the names above it
    can redirect the move."""
    name = os.path.basename(dst)
    if os.path.islink(src):
        die("refusing to merge through a symlink ('{0}')".format(src))
    try:
        st = os.lstat(name, dir_fd=dst_fd)
    except FileNotFoundError:
        st = None
    if st is not None and stat.S_ISLNK(st.st_mode):
        die("refusing to merge through a symlink ('{0}')".format(dst))
    if st is None:
        # a whole subtree moves in one call: report what it actually
        # carried, not "1 entry" for a directory of thousands
        leaves = _count_leaves(src)
        _move_into_place(src, dst_fd, name)
        return leaves
    if os.path.isdir(src) and stat.S_ISDIR(st.st_mode):
        # O_NOFOLLOW on the open, not a check before it: between an
        # `lstat` and a later `open` by name the entry can change
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY
                           | os.O_NOFOLLOW, dir_fd=dst_fd)
        try:
            moved = 0
            for child in sorted(os.listdir(src)):
                moved += _merge_entry(os.path.join(src, child),
                                      os.path.join(dst, child), resume,
                                      child_fd)
        finally:
            os.close(child_fd)
        os.rmdir(src)
        return moved
    if resume and _same_file(src, dst_fd, name):
        os.unlink(src)
        return 0
    die("refusing to overwrite '{0}' in the documents tree — the target "
        "is not pristine".format(dst))
    return 0  # unreachable


def _count_leaves(path: str) -> int:
    """Files (and empty directories) under path, or 1 for a plain file —
    what a move of this entry actually relocates."""
    if not os.path.isdir(path) or os.path.islink(path):
        return 1
    total = 0
    for _, dirnames, filenames in os.walk(path):
        total += len(filenames)
        if not dirnames and not filenames:
            total += 1
    return total


def _collisions(src: str, dst: str, resume: bool = False,
                dst_fd: Optional[int] = None) -> List[str]:
    """Every path under src that cannot be merged into dst: a symlink on
    either side, or a file that already exists at the same path (on a
    resume, one with different content). Computed BEFORE anything moves
    so a refusal leaves the target untouched.

    Walks by descriptor for the same reason the move does, and `merge_
    move` hands it the SAME descriptor it will then move through: a scan
    that resolved the destination by path could reach a different
    directory than the move does, and its verdict -- "nothing here
    collides" -- would then be about a tree nobody writes to."""
    problems: List[str] = []
    name = os.path.basename(dst)
    if os.path.islink(src):
        problems.append("symlink at '{0}'".format(src))
        return problems
    try:
        st = os.lstat(name, dir_fd=dst_fd)
    except FileNotFoundError:
        return problems
    if stat.S_ISLNK(st.st_mode):
        problems.append("symlink at '{0}'".format(dst))
        return problems
    if os.path.isdir(src) and stat.S_ISDIR(st.st_mode):
        child_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY
                           | os.O_NOFOLLOW, dir_fd=dst_fd)
        try:
            for child in sorted(os.listdir(src)):
                problems.extend(_collisions(
                    os.path.join(src, child), os.path.join(dst, child),
                    resume, child_fd))
        finally:
            os.close(child_fd)
        return problems
    if resume and _same_file(src, dst_fd, name):
        return problems
    problems.append("'{0}' already exists".format(dst))
    return problems


def merge_move(src_ctx_dir: str, target_dir: str, resume: bool = False,
               private: Optional[Callable[[List[str]], None]] = None,
               mark_started: Optional[Callable[[], None]] = None
               ) -> List[str]:
    """Move the context tree's children into the target context dir,
    merging into the deploy's directory skeleton at any depth.

    A stock deploy's skeleton contains only directories (possibly nested),
    so merging never collides; an existing FILE at any path the tar also
    carries is a hard refusal (the target is not pristine) — except on a
    resume of an interrupted merge, where an identical file is already
    where it belongs. Cache directories are skipped with a note. Colliding
    paths go to the private callback (they are document names), the count
    to the error.

    `mark_started` is called once, after the collision scan has passed
    and before the first move — the caller records "a restore is under
    way" there. Recording it any earlier would make a refusal by the
    pre-scan (which moves nothing) look to the next run like an
    interrupted restore, whose message would then tell the operator to
    delete pre-existing files this import never placed.

    Returns report lines."""
    lines = []
    os.makedirs(target_dir, exist_ok=True)
    # opened ONCE and used for the scan AND every move below. Resolving
    # target_dir a second time would reopen the window a swapped
    # ancestor exploits, and would let the scan and the move disagree
    # about which directory they are talking about.
    root_fd = os.open(target_dir, os.O_RDONLY | os.O_DIRECTORY
                      | os.O_NOFOLLOW)
    try:
        return _merge_through(src_ctx_dir, target_dir, root_fd, resume,
                              private, mark_started, lines)
    finally:
        os.close(root_fd)


def _merge_through(src_ctx_dir: str, target_dir: str, root_fd: int,
                   resume: bool,
                   private: Optional[Callable[[List[str]], None]],
                   mark_started: Optional[Callable[[], None]],
                   lines: List[str]) -> List[str]:
    """`merge_move`'s body, with the destination descriptor already open
    so it is closed on every path out, refusals included."""
    children = [c for c in sorted(os.listdir(src_ctx_dir))
                if c not in CACHE_DIR_NAMES]
    problems: List[str] = []
    for child in children:
        problems.extend(_collisions(os.path.join(src_ctx_dir, child),
                                    os.path.join(target_dir, child), resume,
                                    root_fd))
    if problems:
        if private:
            private(["documents tree paths the merge refused:"] + problems)
        if resume:
            die("{0} path(s) under {1} hold content that differs from "
                "the tar (itemised in documents-details.txt). If the "
                "interrupted restore placed them, remove them; if they "
                "predate this import the target was never pristine, and "
                "the pre-import snapshot is the way back. Then --resume"
                .format(len(problems), target_dir))
        die("refusing to merge the documents tree — the target is not "
            "pristine ({0} collision(s); nothing was moved and nothing "
            "was recorded, itemised in documents-details.txt). Clear "
            "those paths from {1}, or restore the pre-import snapshot, "
            "then --resume".format(len(problems), target_dir))
    if mark_started:
        mark_started()
    loose: List[str] = []
    lines.extend(_merge_children(src_ctx_dir, target_dir, root_fd,
                                 resume, loose))
    if loose:
        if private:
            private(["loose files moved from the context directory root:"]
                    + loose)
        lines.append("moved {0} loose file(s) from the context directory "
                     "root (named in documents-details.txt)".format(
                         len(loose)))
    return lines


def _merge_children(src_ctx_dir: str, target_dir: str, root_fd: int,
                    resume: bool, loose: List[str]) -> List[str]:
    """One report line per child of the context root, moving each through
    `root_fd`. Split out so `merge_move` can close that descriptor on
    every path out, including a refusal."""
    lines: List[str] = []
    for child in sorted(os.listdir(src_ctx_dir)):
        src = os.path.join(src_ctx_dir, child)
        dst = os.path.join(target_dir, child)
        if child in CACHE_DIR_NAMES:
            lines.append("skipped derived cache directory '{0}' (the "
                         "application regenerates it)".format(child))
            continue
        try:
            os.lstat(child, dir_fd=root_fd)
            existed = True
        except FileNotFoundError:
            existed = False
        is_dir = os.path.isdir(src)
        moved = _merge_entry(src, dst, resume, root_fd)
        if is_dir:
            lines.append("{0} {1}/ ({2} entr{3})".format(
                "merged into existing" if existed else "moved",
                child, moved, "y" if moved == 1 else "ies"))
        else:
            # a loose file at the context root is a document, and a
            # document's name carries a patient's: the report gets a
            # count, the name goes to the root-only details file
            loose.append(child)
    return lines


def _sha256(path: str) -> str:
    """The file's SHA-256, read in 1 MiB chunks (document trees hold files
    too large to slurp)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


STOCK_COLLISION_DIR = "o19-stock-eform-collisions"
STOCK_COLLISION_RECEIPT = "receipt.json"


def _stock_asset_inventory() -> Tuple[dict, str]:
    manifest_dir = os.environ.get(o19manifest.MANIFEST_DIR_ENV,
                                  o19manifest.MANIFEST_DIR)
    path = os.path.join(manifest_dir, "stock-eform-assets.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("stock eForm asset inventory is unavailable or malformed: {0}"
                         .format(exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("stock eForm asset inventory has an unsupported contract")
    rules = data.get("assets", {})
    deployed = data.get("deployed", [])
    if (data.get("format") != 1 or data.get("kind") != "o19-stock-eform-assets"
            or not isinstance(rules, dict)
            or set(rules) != {"blank.rtl", "editControl2.js", "editor_help.html"}
            or not isinstance(deployed, list)
            or any(not isinstance(name, str)
                   or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                   for name in deployed)
            or len(deployed) != len(set(deployed))
            or not set(rules).issubset(deployed)
            or any(not isinstance(rule, dict)
                   or rule.get("policy") not in ("seeded", "managed")
                   or not isinstance(rule.get("sha256"), str)
                   or not re.fullmatch(r"[0-9a-f]{64}", rule["sha256"])
                   for rule in rules.values())):
        raise ValueError("stock eForm asset inventory has an unsupported contract")
    stock_dir = os.environ.get("CARLOS_CTL_O19_STOCK_ASSETS_DIR",
                               os.path.join(os.path.dirname(manifest_dir),
                                            "o19-stock-assets"))
    for name, rule in rules.items():
        stock = os.path.join(stock_dir, name)
        if (os.path.islink(stock) or not os.path.isfile(stock)
                or _sha256(stock) != rule["sha256"]):
            raise ValueError("packaged stock eForm asset {0} differs from its inventory; "
                             "reinstall the compatible carlos-emr package".format(name))
    return rules, stock_dir


def packaged_eform_asset_names() -> Set[str]:
    """Names the installed CARLOS asset deployer can legitimately supply.

    The inventory is part of the installed application package. A target-only
    file with any other name cannot prove that the OSCAR backup contained the
    clinical form's asset, even if somebody placed a nonempty placeholder on
    the destination before the importer ran.
    """
    manifest_dir = os.environ.get(o19manifest.MANIFEST_DIR_ENV,
                                  o19manifest.MANIFEST_DIR)
    path = os.path.join(manifest_dir, "stock-eform-assets.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError("stock eForm asset inventory is unavailable or malformed: {0}"
                         .format(exc)) from exc
    if not isinstance(data, dict):
        raise ValueError("stock eForm asset inventory has an unsupported contract")
    names = data.get("deployed")
    if (data.get("kind") != "o19-stock-eform-assets"
            or data.get("format") != 1 or not isinstance(names, list)
            or any(not isinstance(name, str)
                   or not re.fullmatch(r"[A-Za-z0-9_.-]+", name)
                   for name in names)
            or len(names) != len(set(names))):
        raise ValueError("stock eForm asset inventory has an unsupported contract")
    return set(names)


def _atomic_private_copy(source: str, destination: str) -> None:
    """Copy into a private archive or target without exposing partial bytes."""
    parent = os.path.dirname(destination)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".o19-copy-", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
            shutil.copyfileobj(src, out, 1 << 20)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, destination)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def prepare_stock_collisions(source_ctx: str, target_ctx: str,
                             state_dir: str, tar_sha: str,
                             resume: bool = False,
                             private: Optional[Callable[[List[str]], None]] = None,
                             mark_started: Optional[Callable[[], None]] = None
                             ) -> List[str]:
    """Resolve only the three known stock eForm paths before merging.

    Unknown collisions, symlinks and changed target stock remain blockers.
    The managed JavaScript from OSCAR is archived; the WAR's version stays
    authoritative. A pristine seeded file yields to the clinic's source
    copy, with the stock bytes retained in a private archive. Every step
    is idempotent after a crash between archive and move.
    """
    src_images = os.path.join(source_ctx, "eform", "images")
    dst_images = os.path.join(target_ctx, "eform", "images")
    if not any(os.path.lexists(os.path.join(src_images, name))
               for name in ("blank.rtl", "editControl2.js", "editor_help.html")):
        return []
    try:
        rules, stock_dir = _stock_asset_inventory()
    except ValueError as exc:
        die(str(exc))
    os.makedirs(dst_images, exist_ok=True)
    root_fd = os.open(target_ctx, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        collisions = []
        for child in sorted(os.listdir(source_ctx)):
            if child not in CACHE_DIR_NAMES:
                collisions.extend(_collisions(
                    os.path.join(source_ctx, child),
                    os.path.join(target_ctx, child), resume, root_fd))
    finally:
        os.close(root_fd)
    permitted = {"'{0}' already exists".format(os.path.join(dst_images, name))
                 for name in rules}
    unexpected = [problem for problem in collisions if problem not in permitted]
    if unexpected:
        if private:
            private(["unknown documents tree collisions:"] + unexpected)
        die("refusing to merge the documents tree: {0} unknown path "
            "collision(s) remain (see documents-details.txt)"
            .format(len(unexpected)))
    if mark_started:
        mark_started()
    archive_dir = os.path.join(state_dir, STOCK_COLLISION_DIR)
    os.makedirs(archive_dir, mode=0o700, exist_ok=True)
    receipt_path = os.path.join(archive_dir, STOCK_COLLISION_RECEIPT)
    previous = {}
    if os.path.isfile(receipt_path):
        try:
            with open(receipt_path, encoding="utf-8") as fh:
                previous = json.load(fh)
        except (OSError, ValueError) as exc:
            die("stock collision receipt is unreadable: {0}".format(exc))
        if previous.get("format") != 1 or previous.get("tar_sha256") != tar_sha:
            die("stock collision receipt belongs to a different documents tar")
    items = dict(previous.get("items", {}))
    lines = []
    for name, rule in sorted(rules.items()):
        source = os.path.join(src_images, name)
        if not os.path.lexists(source):
            continue
        target = os.path.join(dst_images, name)
        if os.path.islink(source) or not os.path.isfile(source):
            die("source stock eForm path {0} is not a regular file".format(name))
        if os.path.lexists(target) and (os.path.islink(target)
                                          or not os.path.isfile(target)):
            die("target stock eForm path {0} is not a regular file".format(name))
        source_sha = _sha256(source)
        target_sha = _sha256(target) if os.path.isfile(target) else None
        old = items.get(name)
        if old and (old.get("source_sha256") != source_sha
                    or old.get("policy") != rule["policy"]):
            die("stock eForm collision receipt for {0} disagrees with "
                "the source tar".format(name))
        source_archive = os.path.join(archive_dir, name + ".source")
        target_archive = os.path.join(archive_dir, name + ".stock")
        if rule["policy"] == "managed":
            if target_sha and target_sha != rule["sha256"]:
                die("target managed eForm asset {0} differs from the "
                    "packaged stock; resolve it before import".format(name))
            if os.path.exists(source_archive):
                if _sha256(source_archive) != source_sha:
                    die("archived source eForm asset {0} has changed".format(name))
            else:
                _atomic_private_copy(source, source_archive)
            os.unlink(source)
            if target_sha is None:
                _atomic_private_copy(os.path.join(stock_dir, name), target)
            lines.append("managed eForm asset {0}: source archived; packaged "
                         "asset retained".format(name))
        elif target_sha:
            if (target_sha == source_sha and old
                    and old.get("archived_stock") is False):
                # The target had no stock file on the first pass. A crash
                # after merge installed the source copy but created no
                # .stock archive; the signed receipt binds that history.
                pass
            elif target_sha == source_sha and os.path.isfile(target_archive):
                if _sha256(target_archive) != rule["sha256"]:
                    die("archived stock eForm asset {0} has changed".format(name))
                # Resume after the earlier merge: the source file in this
                # extraction is identical to the installed clinic file.
            else:
                if target_sha != rule["sha256"]:
                    die("target seeded eForm asset {0} differs from pristine "
                        "stock; resolve its ownership before import".format(name))
                if os.path.isfile(target_archive):
                    if _sha256(target_archive) != target_sha:
                        die("archived stock eForm asset {0} has changed".format(name))
                else:
                    _atomic_private_copy(target, target_archive)
                os.unlink(target)
            lines.append("seeded eForm asset {0}: pristine stock archived; "
                         "clinic source retained".format(name))
        items[name] = {"policy": rule["policy"],
                       "source_sha256": source_sha,
                       "stock_sha256": rule["sha256"],
                       "archived_stock": os.path.isfile(target_archive)
                       if rule["policy"] == "seeded" else False}
        fd, tmp = tempfile.mkstemp(prefix=".stock-receipt-", dir=archive_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"format": 1, "tar_sha256": tar_sha,
                           "items": items}, fh, sort_keys=True, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, receipt_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return lines


def stock_collision_problems(state_dir: str, tar_sha: str, ctx_root: str,
                             source_assets: Set[str]) -> List[str]:
    """Verify the private collision receipt and both surviving byte copies.

    This is read-only and runs at P7, including when a resumed import skips
    the already-completed documents phase. The managed source asset is kept
    only in the private archive, so its deletion would otherwise be silent.
    """
    rules, _stock_dir = _stock_asset_inventory()
    required = set(rules).intersection(source_assets)
    if not required:
        return []
    archive_dir = os.path.join(state_dir, STOCK_COLLISION_DIR)
    receipt_path = os.path.join(archive_dir, STOCK_COLLISION_RECEIPT)
    try:
        with open(receipt_path, encoding="utf-8") as fh:
            receipt = json.load(fh)
    except (OSError, ValueError) as exc:
        return ["stock eForm collision receipt is missing or unreadable: {0}"
                .format(exc)]
    if not isinstance(receipt, dict):
        return ["stock eForm collision receipt has an unsupported contract"]
    if (receipt.get("format") != 1 or receipt.get("tar_sha256") != tar_sha
            or not isinstance(receipt.get("items"), dict)
            or set(receipt["items"]) != required):
        return ["stock eForm collision receipt does not bind this source tar"]
    problems = []
    for name in sorted(required):
        item = receipt["items"][name]
        rule = rules[name]
        source_sha = item.get("source_sha256") if isinstance(item, dict) else None
        if (not isinstance(source_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", source_sha)
                or item.get("policy") != rule["policy"]
                or item.get("stock_sha256") != rule["sha256"]
                or type(item.get("archived_stock")) is not bool):
            problems.append("stock eForm receipt entry for {0} is invalid".format(name))
            continue
        target = os.path.join(ctx_root, "eform", "images", name)
        expected = rule["sha256"] if rule["policy"] == "managed" else source_sha
        if (os.path.islink(target) or not os.path.isfile(target)
                or _sha256(target) != expected):
            problems.append("restored stock eForm asset {0} differs from its receipt"
                            .format(name))
        archive = os.path.join(archive_dir, name + (".source" if rule["policy"] == "managed" else ".stock"))
        if rule["policy"] == "managed" or item["archived_stock"]:
            archive_sha = source_sha if rule["policy"] == "managed" else rule["sha256"]
            if (os.path.islink(archive) or not os.path.isfile(archive)
                    or _sha256(archive) != archive_sha):
                problems.append("private stock eForm archive for {0} is missing or altered"
                                .format(name))
    return problems


def relocate_hrm_reports(ctx_root: str,
                         private: Optional[Callable[[List[str]], None]] = None,
                         reserved: Optional[Set[str]] = None
                         ) -> List[str]:
    """Move O19's HRM report files into document/ (DOCUMENT_DIR), where
    CARLOS's HRM reader looks for them. O19 keeps them nested (OMD_hrm
    is <ctx>/hrm/, the downloads under hrm/sftp_downloads/<date>/
    decrypted/), so the whole hrm/ tree is walked, files only, links
    skipped. Two copies of one basename are fine when their content is
    identical (one is kept); differing content under one name, or a
    name already present in document/, is fatal — the basename rewrite
    of HRMDocument.reportFile could not tell them apart. Names go to the
    private callback, the count to the error.

    `reserved` is every docfilename the target's `document` rows claim.
    A name in it is refused even when no file sits at that path: the row
    whose file the tar did not carry would otherwise be satisfied by
    this HRM report, and reconciliation — which only asks whether a file
    of that name exists — would pass while one patient's chart served
    another patient's hospital report.

    Nothing moves until the whole scan is clean: the refusal tells the
    operator to resolve the names in the source tree, and that tree must
    still hold them when they go looking.

    document/ is opened ONCE, `O_NOFOLLOW`, and every destination check
    and move goes through that descriptor (`_move_into_place`), never by
    path. The scan hashes every candidate before the first move, so a
    path-based `shutil.move` left a window of minutes in which a
    directory symlink planted at document/<name> -- by the service
    account, which owns the tree -- would have sent the report (patient
    PHI) wherever the link pointed; demonstrated, then closed."""
    src_dir = os.path.join(ctx_root, HRM_INCOMING_DIR)
    if not os.path.isdir(src_dir):
        return []
    doc_dir = os.path.join(ctx_root, "document")
    os.makedirs(doc_dir, exist_ok=True)
    try:
        doc_fd = os.open(doc_dir, os.O_RDONLY | os.O_DIRECTORY
                         | os.O_NOFOLLOW)
    except OSError as exc:
        # ELOOP: a symlink where the skeleton directory belongs. The
        # import never creates one, so it is foreign — refused, never
        # followed
        die("cannot open {0} as a directory ({1}); the documents tree is "
            "not in a state this import can repair".format(
                doc_dir, exc.strerror))
    try:
        return _relocate_hrm_through(src_dir, doc_fd, private,
                                     reserved or set())
    finally:
        os.close(doc_fd)


def _relocate_hrm_through(src_dir: str, doc_fd: int,
                          private: Optional[Callable[[List[str]], None]],
                          claimed: Set[str]) -> List[str]:
    """`relocate_hrm_reports`' body, with document/ already open so the
    descriptor is closed on every path out, refusals included."""
    by_name: Dict[str, List[str]] = {}
    for dirpath, dirnames, filenames in os.walk(src_dir):
        dirnames[:] = sorted(d for d in dirnames
                             if not os.path.islink(os.path.join(dirpath, d)))
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            by_name.setdefault(name, []).append(path)
    problems = []
    plan = []            # (name, keep_path, drop_paths, already_placed)
    for name in sorted(by_name):
        paths = by_name[name]
        digests = {_sha256(p) for p in paths}
        if len(digests) > 1:
            problems.append("{0}: {1} differing copies under hrm/".format(
                name, len(paths)))
            continue
        if name in claimed:
            # a document row already answers to this name; see the
            # docstring — an absent file is the dangerous case, not the
            # present one
            problems.append("{0}: a document row already claims this "
                            "name".format(name))
            continue
        try:
            os.lstat(name, dir_fd=doc_fd)
            present = True
        except FileNotFoundError:
            present = False
        if present:
            # _same_file reads the destination THROUGH the descriptor
            # with O_NOFOLLOW: a plain file with this content is an
            # interrupted relocation that already placed it; a link or
            # anything else is a collision
            if _same_file(paths[0], doc_fd, name):
                plan.append((name, None, paths, True))
                continue
            problems.append("{0}: collides with an existing document/ "
                            "file".format(name))
            continue
        plan.append((name, paths[0], paths[1:], False))
    if problems:
        if private:
            private(["HRM report files the import cannot relocate: "]
                    + problems)
        die("{0} HRM report name(s) cannot be relocated into document/ "
            "(differing copies of one name, a name a document row "
            "claims, or a name document/ already holds — itemised in "
            "documents-details.txt); resolve them in the source tree "
            "(nothing under hrm/ has been moved) and re-run with "
            "--resume".format(len(problems)))
    moved = deduped = 0
    for name, keep, drop, already in plan:
        if not already:
            _move_into_place(keep, doc_fd, name)
            moved += 1
        for p in drop:
            os.unlink(p)
            deduped += 1
    # leave no empty dated directories behind (files only were moved)
    for dirpath, dirnames, filenames in os.walk(src_dir, topdown=False):
        if dirpath != src_dir and not dirnames and not filenames:
            try:
                os.rmdir(dirpath)
            except OSError:
                # Cosmetic tidy-up after the files are already placed: a
                # directory that turned out not to be empty, or cannot be
                # removed, is harmless to leave behind.
                pass
    if not moved and not deduped:
        return []  # nothing left under hrm/ (a resume after the move)
    return ["moved {0} HRM report file(s) from {1}/ into document/ (the "
            "location CARLOS reads HRM reports from; {2} identical "
            "duplicate(s) dropped)".format(moved, HRM_INCOMING_DIR, deduped)]


def apply_ownership(root: str, dev_target: bool) -> None:
    """Hand the restored document tree to the service account.

    Refuses outright if the tree holds a symbolic link: neither the tar
    nor the merge path ever creates one, so a link here is foreign, and
    a root-run recursive chown that followed it would hand the
    unprivileged account ownership of whatever it points at. Skipped on
    a dev target or when not running as root."""
    if dev_target or os.geteuid() != 0:
        warn("skipping chown of {0} (dev target)".format(root))
        return
    # chown follows symlinks unless told not to; -h is what stops it.
    # This tree is owned by the unprivileged service account, which can
    # plant a link, and a root-run `chown -R carlos:carlos` would then
    # hand that account ownership of whatever the link points at. The tar
    # and merge paths refuse links, so one here is foreign — refused
    # rather than repaired, with -h as the belt to that braces.
    # -print0: a link whose name holds a space is one link, not two, and
    # the count in the refusal is what the operator goes looking for.
    stray = run(["find", root, "-type", "l", "-print0"],
                capture_output=True)
    if stray.returncode != 0:
        # an unreadable tree is not an absent one: chowning it blind is
        # exactly the case this check exists to prevent
        die("could not scan the documents tree for symbolic links (find "
            "exited {0}); {1} is not in a state this import can "
            "repair.".format(stray.returncode, root))
    links = [n for n in stray.stdout.split("\0") if n]
    if links:
        die("the documents tree holds {0} symbolic link(s); the import "
            "never creates one, so these are foreign. Remove them from "
            "{1} and re-run with --resume.".format(len(links), root))
    # the identity and modes are the DEPLOYMENT's: the tree has to be
    # readable by whatever the application runs as on this host
    from .o19import import HOST
    owner, dir_mode, file_mode = HOST.document_ownership()
    cp = run(["chown", "-Rh", "{0}:{0}".format(owner), root])
    if cp.returncode != 0:
        die("chown of the documents tree failed")
    # directories setgid 2750, files 0640 (matches the tmpfiles skeleton);
    # a failed repair would leave files the service cannot read, which the
    # root-run reconciliation below would not notice — so it is fatal
    for kind, mode in (("d", dir_mode), ("f", file_mode)):
        cp = run(["find", root, "-type", kind, "-exec", "chmod", mode,
                  "{}", "+"])
        if cp.returncode != 0:
            die("permission repair of the documents tree failed (find "
                "-type {0} -exec chmod {1})".format(kind, mode))


# --------------------------------------------------------------------------
# reconciliation + CSV export drivers
# --------------------------------------------------------------------------

def reconcile(query, dst_schema: str, ctx_root: str,
              source_document_names: Optional[Set[str]] = None,
              source_asset_names: Optional[Set[str]] = None,
              packaged_asset_names: Optional[Set[str]] = None,
              placeholders: Optional[Dict[int, str]] = None,
              absent_assets: Optional[Set[Tuple[str, str]]] = None,
              ) -> Tuple[List[str], List[str], List[str]]:
    """(blocking_problems, report_lines, private_lines) for the restored
    tree. File and form names can carry a patient's or a clinician's
    name: they appear in the problems (written to the root-only details
    file) and the private lines, never in the report lines.

    `absent_assets` holds the `(fid, reference)` pairs the operator signed
    off as absent from the source (see `eform_asset_gaps`). Only a missing
    file for exactly such a pair is carried; every other check stands."""
    problems: List[str] = []
    lines: List[str] = []
    private: List[str] = []
    unroutable: List[str] = []
    signed_off = set(absent_assets or ())
    referenced: Set[Tuple[str, str]] = set()
    carried: List[str] = []
    doc_dir = os.path.join(ctx_root, "document")

    rows = [(r[0], r[1]) for r in query(
        "SELECT document_no, docfilename FROM `{0}`.document"
        .format(dst_schema)) if len(r) >= 2]
    missing, empty = classify_document_files(rows, doc_dir)
    problems.extend("missing file for " + m for m in missing)
    problems.extend("empty file for " + e for e in empty)
    if source_document_names is not None:
        pending = set(placeholders or {})
        for doc_no, filename in rows:
            number = int(doc_no) if placeholders else None
            if number in pending:
                pending.remove(number)
                expected = placeholder_name(number)
                if filename != expected or not is_placeholder(os.path.join(doc_dir, expected)):
                    problems.append("document {0}: source-unavailable PDF is missing "
                                    "or differs from the generated notice".format(doc_no))
            elif filename and filename not in source_document_names:
                problems.append("document {0}: {1} has no file in the "
                                "source documents tar".format(doc_no, filename))
        problems.extend("document {0}: no target row for the source-unavailable PDF"
                        .format(number) for number in sorted(pending))
        if placeholders:
            wrong_metadata = query(
                "SELECT d.document_no FROM {0}.document d WHERE {1} AND NOT "
                "(BINARY d.contenttype <=> 'application/pdf' AND d.number_of_pages <=> 1)"
                .format(o19etl.ident(dst_schema), placeholder_predicate(placeholders, "d")))
            problems.extend("document {0}: source-unavailable PDF metadata differs"
                            .format(row[0]) for row in wrong_metadata)

    _, hrm_select = hrm_rewrite_sql(dst_schema, os.path.dirname(ctx_root))
    hrm_rows = [(r[0], r[1]) for r in query(hrm_select)
                if len(r) >= 2]
    # HRM reports were relocated INTO document/ and are referenced by
    # HRMDocument, not by a document row: counting them as orphans would
    # make every HRM clinic's orphan figure meaningless
    known = {f for _, f in rows}
    known |= {os.path.basename(p.replace("\\", "/"))
              for _, p in hrm_rows if p}
    orphan_total, orphan_sample = find_orphans(doc_dir, known)
    if orphan_total:
        lines.append("{0} orphan file(s) on disk with no document or HRM "
                     "row (report-only; the first {1} are named in "
                     "documents-details.txt)".format(
                         orphan_total, len(orphan_sample)))
        private.append("orphan files with no document or HRM row: "
                       + ", ".join(orphan_sample))
    lines.append("{0} document row(s) reconciled against {1}".format(
        len(rows), doc_dir))

    image_dir = os.path.join(ctx_root, "eform", "images")
    eform_rows = query(
        "SELECT fid, form_name, form_html FROM `{0}`.eform WHERE "
        "form_html LIKE '%oscar_image_path%'".format(dst_schema))
    checked = 0
    for r in eform_rows:
        if len(r) < 3:
            continue
        fid, form_name, html = r[0], r[1], r[2]
        for ref in image_refs(html):
            checked += 1
            # image_refs already stripped the fragment and query and
            # percent-decoded: decoding twice would split a name that
            # legitimately contains '#' or '&' as %23 / %26
            asset = ref
            if not asset:
                continue  # a bare `#fragment`: no request is made
            pair = (str(fid), ref)
            referenced.add(pair)
            if not contained(image_dir, asset):
                # a traversal-shaped reference stays BLOCKING: unlike a
                # subdirectory or a query suffix it is not a form
                # addressing a present asset wrongly, and the operator
                # should not be able to complete a migration carrying one
                problems.append(
                    "eForm '{0}' (fid {1}) image reference escapes "
                    "eform/images: {2}".format(form_name, fid, ref))
            elif "/" in asset or "\\" in asset:
                # the route validates imagefile as ONE path component:
                # a subdirectory reference is a broken image at runtime
                unroutable.append(
                    "eForm '{0}' (fid {1}) image reference {2} names a "
                    "subdirectory — CARLOS serves eform/images as a flat "
                    "directory".format(form_name, fid, ref))
            elif not os.path.isfile(os.path.join(image_dir, asset)):
                bare = asset.split("?", 1)[0] if "?" in asset else ""
                if bare and os.path.isfile(os.path.join(image_dir, bare)):
                    unroutable.append(
                        "eForm '{0}' (fid {1}) image reference {2} carries "
                        "a query suffix that CARLOS does not strip (the "
                        "asset {3} is present)".format(
                            form_name, fid, ref, bare))
                elif pair in signed_off:
                    # No stand-in is written. An empty script or a blank
                    # image would answer the request, hide the gap from the
                    # clinic and later pass for the clinic's own file.
                    carried.append(
                        "eForm '{0}' (fid {1}): {2}".format(
                            form_name, fid, ref))
                else:
                    problems.append(
                        "eForm '{0}' (fid {1}) references missing image "
                        "asset: {2}".format(form_name, fid, ref))
            elif (source_asset_names is not None
                  and asset not in source_asset_names
                  and asset not in (packaged_asset_names or set())):
                problems.append(
                    "eForm '{0}' (fid {1}) asset {2} has no file in the "
                    "source documents tar and is not a packaged CARLOS "
                    "asset".format(form_name, fid, asset))
    lines.append("{0} eForm image reference(s) checked".format(checked))
    # The sign-off names forms and references. One the imported forms no
    # longer make was not reviewed against this target.
    problems.extend(
        "eForm fid {0}: the imported form does not reference {1}, which was "
        "signed off as absent from the source".format(fid, ref)
        for fid, ref in sorted(signed_off - referenced))
    if carried:
        lines.append("{0} eForm asset reference(s) absent from the OSCAR 19 "
                     "backup, carried without a file under --accept {1} "
                     "(itemised in documents-details.txt)".format(
                         len(carried), MISSING_EFORM_ASSETS_ACCEPT))
        private.append("eForm assets absent from the OSCAR 19 backup (no "
                       "stand-in file was created; each form opens without "
                       "the asset until the clinic uploads the genuine file "
                       "to the eForm Image Library after the import):")
        private.extend(carried)
    if unroutable:
        # These two shapes are the form HTML addressing a PRESENT image
        # wrongly, not a missing file: the only fix is an edit to
        # eform.form_html in the target. Blocking a cutover on them would
        # leave the operator with a refusal they cannot clear (there is
        # no --accept for it, and no tar can change a form's HTML), for a
        # broken image on a template — never an unreadable clinical
        # record. Reported, not blocking. A reference that ESCAPES
        # eform/images is a different shape and stays blocking above.
        lines.append("{0} eForm image reference(s) name an asset CARLOS "
                     "cannot route to (report-only; the assets are "
                     "present — each needs eform.form_html edited in the "
                     "target, itemised in documents-details.txt)".format(
                         len(unroutable)))
        private.append("eForm image references CARLOS cannot route to "
                       "(edit eform.form_html for each):")
        private.extend(unroutable)

    # the document rows' names are handed over so a document file can
    # never stand in for an HRM report of the same basename
    problems.extend("missing HRM report for " + p
                    for p in classify_hrm_files(hrm_rows, doc_dir,
                                                claimed={served_name(f)
                                                         for _, f in rows
                                                         if f}))
    lines.append("{0} HRM report row(s) reconciled against {1}".format(
        len(hrm_rows), doc_dir))
    return problems, lines, private


def source_document_entries(entries: List[Tuple[str, str, int]],
                            context: str) -> Dict[str, Optional[int]]:
    """Top-level document names in the tar, with file sizes or None for directories."""
    prefix = context + "/document/"
    names: Dict[str, Optional[int]] = {}
    for kind, raw, size in entries:
        clean = os.path.normpath(raw)
        if clean.startswith(prefix):
            name, sep, _ = clean[len(prefix):].partition("/")
            if not sep and kind == o19bundle.TAR_TYPE_FILE:
                names[name] = size
            else:
                names.setdefault(name, None)
    return names


def source_document_names(entries: List[Tuple[str, str, int]],
                          context: str) -> Set[str]:
    """Exact flat document filenames actually carried by the source tar."""
    return {name for name, size in source_document_entries(entries, context).items()
            if size is not None}


def source_document_rows(query, schema: str, table: str):
    return query(
        "SELECT document_no, docfilename FROM {0}.{1} WHERE docfilename IS NOT NULL "
        "AND BINARY docfilename <> '' ORDER BY document_no"
        .format(o19etl.ident(schema), o19etl.ident(table)))


def claimed_document_names(query, schema):
    rows = query("SELECT DISTINCT BINARY CONVERT(docfilename USING utf8mb4) FROM {0}.document "
                 "WHERE docfilename IS NOT NULL AND BINARY docfilename <> ''".format(o19etl.ident(schema)))
    return {served_name(name) for name, in rows}


def document_source_gaps(query, schema: str, table: str,
                         entries: Dict[str, Optional[int]]) -> Tuple[Dict[int, str], List[str]]:
    """List absent attachments eligible for a notice and other document problems."""
    rows = source_document_rows(query, schema, table)
    return attachment_gaps(rows, entries, set(entries) | {served_name(name) for _, name in rows})


def attachment_gaps(rows, entries, reserved):
    missing = {}
    blocked = []
    for doc_no, filename in rows:
        reason = document_name_problem(filename)
        if not reason and filename not in entries:
            number = int(doc_no)
            if placeholder_name(number) not in reserved:
                missing[number] = filename
                continue
            reason = "the source already uses the placeholder's filename"
        elif not reason and entries[filename] is None:
            reason = "the archive path is a directory"
        elif not reason and entries[filename] == 0:
            reason = "the source file is empty"
        if reason:
            blocked.append("document {0}: {1!r} ({2})".format(doc_no, filename, reason))
    return missing, blocked


def placeholder_name(document_no: int) -> str:
    """Use the chart document ID so every notice has a stable, distinct path."""
    return "{0}{1}.pdf".format(PLACEHOLDER_PREFIX, document_no)


def placeholder_predicate(document_ids, alias: str) -> str:
    """Select only the staged IDs confirmed missing from the archive."""
    return "{0}.document_no IN ({1})".format(
        alias, ", ".join(str(number) for number in sorted(document_ids)))


def placeholder_values(alias: str) -> Dict[str, str]:
    """Only these file fields change when the original is replaced by a notice."""
    return {
        "docfilename": "CONCAT('{0}', {1}.document_no, '.pdf')".format(
            PLACEHOLDER_PREFIX, alias),
        "contenttype": "'application/pdf'",
        "number_of_pages": "1",
    }


def placeholder_pdf() -> bytes:
    """A one-page PDF with a fixed notice and no patient data or original filename."""
    page = (b"BT /F1 22 Tf 54 720 Td (Source document unavailable) Tj "
            b"/F1 12 Tf 0 -32 Td "
            b"(The original file was absent from the OSCAR 19 backup.) Tj "
            b"0 -20 Td (This page marks the missing source attachment.) Tj ET\n")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(page) + page + b"endstream",
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(objects) + 1, xref))
    return bytes(pdf)


PLACEHOLDER_PDF = placeholder_pdf()


def is_placeholder(path: str, dir_fd: Optional[int] = None) -> bool:
    """Verify the exact notice in a regular file without following the filename as a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        try:
            return (stat.S_ISREG(os.fstat(fd).st_mode)
                    and os.read(fd, len(PLACEHOLDER_PDF) + 1) == PLACEHOLDER_PDF)
        finally:
            os.close(fd)
    except OSError:
        return False


def placeholder_lines(missing: Dict[int, str]) -> List[str]:
    """Private lookup from the original source filename to each notice."""
    return ["document {0}: {1!r} absent from the OSCAR 19 backup; notice {2}"
            .format(number, filename, placeholder_name(number))
            for number, filename in sorted(missing.items())]


def placeholders_digest(missing: Dict[int, str]) -> str:
    """Bind the document checkpoint to the exact staged IDs and original names."""
    return hashlib.sha256(json.dumps(sorted(missing.items())).encode("ascii")).hexdigest()


def install_placeholders(query, src: str, dst: str, ctx_root: str,
                         missing: Dict[int, str]) -> List[str]:
    """Publish complete notices before repointing chart rows. Repeat safely on resume."""
    target_rows = query("SELECT document_no, docfilename FROM {0}.document"
                        .format(o19etl.ident(dst)))
    target_names = {int(row[0]): row[1] for row in target_rows}
    reserved = {served_name(filename) for number, filename in target_names.items()
                if filename and (number not in missing or filename != placeholder_name(number))}
    _, hrm_select = hrm_rewrite_sql(dst, os.path.dirname(ctx_root))
    reserved.update(served_name(row[1]) for row in query(hrm_select) if row[1])

    root_fd = os.open(ctx_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            os.mkdir("document", mode=0o750, dir_fd=root_fd)
        except FileExistsError:
            pass  # existing directory is opened without following links below
        else:
            os.fsync(root_fd)
        doc_fd = os.open("document", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                         dir_fd=root_fd)
    finally:
        os.close(root_fd)
    try:
        open_dir = _fd_dir(doc_fd)
        problems = []
        for number, original in missing.items():
            name = placeholder_name(number)
            if target_names.get(number) not in (original, name):
                problems.append("document {0}: target filename differs from the staged source"
                                .format(number))
            if os.path.lexists(os.path.join(open_dir, original)):
                problems.append("document {0}: original path {1!r} already holds a target entry"
                                .format(number, original))
            if name in reserved or (os.path.lexists(os.path.join(open_dir, name))
                                    and not is_placeholder(name, dir_fd=doc_fd)):
                problems.append("document {0}: notice path {1!r} is already in use"
                                .format(number, name))
        if problems:
            return problems
        for number in missing:
            name = placeholder_name(number)
            if is_placeholder(name, dir_fd=doc_fd):
                continue
            with tempfile.NamedTemporaryFile(dir=open_dir, prefix=".o19-notice-") as handle:
                handle.write(PLACEHOLDER_PDF)
                handle.flush()
                os.fsync(handle.fileno())
                os.link(os.path.basename(handle.name), name, src_dir_fd=doc_fd,
                        dst_dir_fd=doc_fd, follow_symlinks=False)
        os.fsync(doc_fd)
    finally:
        os.close(doc_fd)

    values = placeholder_values("s")
    assignments = ", ".join("d.{0} = {1}".format(column, value)
                            for column, value in values.items())
    query("UPDATE {0}.document d JOIN {1}.document s USING (document_no) "
          "SET {2} WHERE {3} AND (BINARY d.docfilename = BINARY CONVERT(s.docfilename USING utf8mb4) "
          "OR BINARY d.docfilename = BINARY {4})".format(
              o19etl.ident(dst), o19etl.ident(src), assignments,
              placeholder_predicate(missing, "s"), values["docfilename"]))
    return []


def source_eform_asset_names(entries: List[Tuple[str, str, int]],
                             context: str) -> Set[str]:
    """Exact flat eForm asset names actually carried by the source tar."""
    prefix = context + "/eform/images/"
    names = set()
    for kind, raw, _size in entries:
        if kind != o19bundle.TAR_TYPE_FILE:
            continue
        clean = os.path.normpath(raw)
        while clean.startswith("./"):
            clean = clean[2:]
        if clean.startswith(prefix):
            name = clean[len(prefix):]
            if name and "/" not in name:
                names.add(name)
    return names


def eform_asset_gaps(query, schema: str, table: str, assets: Set[str],
                     ) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """Static eForm asset references that no available file can answer.

    Returns `(gaps, escapes)`. A gap is `(fid, form name, reference)` for a
    flat reference with no file among `assets` (the source archive's, plus
    the packaged ones on a packaged target); it is what --accept
    missing-eform-assets signs off. An escape is a line for a reference
    that leaves eform/images, which no sign-off covers.

    Read from the staged SOURCE rows at assessment, at P5 and again at P7,
    so all three judge the same forms. The canonical Rich Text Letter row
    is left out because the import replaces its HTML with the packaged
    form."""
    from . import o19roles

    marker = "${oscar_image_path}"
    gaps = []
    escapes = []
    for fid, name, html in query(
            "SELECT fid, form_name, form_html FROM {0}.{1} "
            "WHERE form_html LIKE '%oscar_image_path%' AND NOT COALESCE(({2}), 0)"
            .format(o19etl.ident(schema), o19etl.ident(table),
                    o19roles.RTL_CANONICAL_PREDICATE)):
        for ref in image_refs(html.replace(marker + "/", marker)):
            normalized = os.path.normpath(ref)
            if "\0" in ref or os.path.isabs(ref) or normalized == ".." or normalized.startswith("../"):
                escapes.append("eForm {0} (fid {1}): {2!r} escapes eform/images"
                               .format(name, fid, ref))
            elif not ("/" in ref or "\\" in ref
                      or ref in assets or ref.split("?", 1)[0] in assets):
                gaps.append((str(fid), name, ref))
    # by form number, then name: the row order of an unordered SELECT must
    # not decide what the details file or the checkpoint digest looks like
    return sorted(gaps, key=lambda gap: (len(gap[0]), gap[0], gap[2])), escapes


def asset_gap_lines(gaps: List[Tuple[str, str, str]]) -> List[str]:
    """Private list of the forms and the files they ask for."""
    return ["eForm {0} (fid {1}): {2!r} is missing from the source and packaged assets"
            .format(name, fid, ref) for fid, name, ref in gaps]


def asset_gap_pairs(gaps: List[Tuple[str, str, str]]) -> Set[Tuple[str, str]]:
    """The `(fid, reference)` pairs `reconcile` carries under the sign-off."""
    return {(fid, ref) for fid, _name, ref in gaps}


def asset_gaps_digest(gaps: List[Tuple[str, str, str]]) -> str:
    """Bind the document checkpoint to the exact forms and references signed off."""
    return hashlib.sha256(
        json.dumps(sorted(asset_gap_pairs(gaps))).encode("ascii")).hexdigest()


def _differing_hrm_files(path, context, incoming, documents, claimed):
    """Compare exactly the basenames P5 would coalesce under document/."""
    conflicts = set()
    pending = {}
    for name, members in incoming.items():
        if name in claimed or (len(members) == 1 and name not in documents):
            continue
        candidates = dict(members)
        if name in documents:
            candidates[os.path.join(context, "document", name)] = documents[name]
        sizes = set(candidates.values())
        if len(sizes) != 1:
            # Also catches a destination directory (its size is None).
            conflicts.add(name)
        elif sizes != {0}:
            pending.update(candidates)
    if pending:
        first_digest = {}
        # Read only the colliding payloads from the validated private archive.
        # Forward iteration through GzipFile supports concatenated gzip members as
        # in read_documents_archive. A plain tar can seek past unrelated files.
        with tarfile.open(path, "r:gz" if path.endswith(".gz") else "r:") as archive:
            for member in iter(archive.next, None):
                archive.members.clear()  # Python 3.12 otherwise retains all the visited headers
                key = os.path.normpath(member.name)
                if key not in pending:
                    continue
                if not member.isreg() or member.size != pending.pop(key):
                    raise ValueError("HRM file membership changed after archive validation")
                with archive.extractfile(member) as content:
                    digest = hashlib.file_digest(content, "sha256").digest()
                name = os.path.basename(key)
                if digest != first_digest.setdefault(name, digest):
                    conflicts.add(name)
                if not pending:
                    break
        if pending:
            raise ValueError("an HRM file for comparison disappeared after archive validation")
    return conflicts


def source_document_findings(ctx, schema: str, tables: Dict[str, str]) -> List[Dict]:
    """Assess archived attachments and assets against the staged rows without extracting files."""
    from . import o19_preflight, o19import

    details = os.path.join(ctx["state_dir"], DOCUMENT_PREFLIGHT_DETAILS)
    try:
        # Loose top-level files are a finding of their own, below, with
        # their sign-off: the rest of the archive is still assessed.
        entries, context = read_documents_archive(ctx["documents"], allow_loose=True)
    except o19bundle.ARCHIVE_ERRORS as exc:
        o19import.write_private(details, "Cannot read the source documents archive: {0}\n".format(exc))
        return [o19_preflight.finding(
            "documents-archive", o19_preflight.BLOCKER, "the source documents archive cannot be used",
            "See {0} for details. Supply a readable export.".format(DOCUMENT_PREFLIGHT_DETAILS))]
    ctx["document_archive"] = entries, context

    query = ctx["query"]
    documents = source_document_entries(entries, context)
    chart_rows = source_document_rows(query, schema, tables["document"]) if "document" in tables else []
    claimed = {served_name(name) for _, name in chart_rows}
    hrm_rows = []
    if "hrmdocument" in tables:
        hrm_rows = query("SELECT id, reportFile FROM {0}.{1} WHERE reportFile IS NOT NULL "
                         "AND BINARY reportFile <> ''".format(o19etl.ident(schema), o19etl.ident(tables["hrmdocument"])))
    hrm_prefix = context + "/" + HRM_INCOMING_DIR + "/"
    incoming = {}
    for kind, raw, size in entries:
        path = os.path.normpath(raw)
        if kind == o19bundle.TAR_TYPE_FILE and path.startswith(hrm_prefix):
            incoming.setdefault(os.path.basename(path), {})[path] = size
    report_names = {served_name(report) for _, report in hrm_rows}
    reserved = set(documents) | claimed | incoming.keys() | report_names
    missing, blocked = attachment_gaps(chart_rows, documents, reserved)
    if len(hrm_rows) > 1:
        blocked.extend(source_hrm_basename_problems(query, schema, tables["hrmdocument"], ctx["target_db"]))
    # P5 moves every incoming HRM file, including ones without an HRM row.
    # A chart row owns its basename even when its attachment is missing.
    for name in sorted(claimed & (incoming.keys() | report_names)):
        blocked.append("HRM report {0!r}: a chart document already claims this filename".format(name))
    try:
        conflicts = _differing_hrm_files(ctx["documents"], context, incoming, documents, claimed)
        blocked.extend("HRM report {0!r}: conflicting files would share this filename in document/".format(name)
                       for name in sorted(conflicts))
    except o19bundle.ARCHIVE_ERRORS as exc:
        blocked.append("Cannot compare colliding HRM files in the source archive: {0}".format(exc))
    for number, report in hrm_rows:
        name = served_name(report)
        if name not in claimed and not (documents.get(name) or any(incoming.get(name, {}).values())):
            blocked.append("HRMDocument {0}: {1!r} has no nonempty source report".format(number, report))
    asset_gaps = []
    if "eform" in tables:
        assets = source_eform_asset_names(entries, context)
        if not ctx["dev_target"]:
            assets.update(packaged_eform_asset_names())
        asset_gaps, escapes = eform_asset_gaps(query, schema, tables["eform"], assets)
        blocked.extend(escapes)

    findings = []
    loose = loose_entry_files(entries)
    if loose:
        findings.append(o19_preflight.finding(
            LOOSE_ARCHIVE_FILES_ACCEPT, o19_preflight.BLOCKER,
            "{0} file(s) at the top level of the documents archive, outside the "
            "context directory '{1}'".format(len(loose), context),
            "See {0}. These files sit beside the OSCAR document tree, not in it, so "
            "nothing in the clinic's records can refer to them. Rebuild the archive "
            "from the context directory (tar -C /var/lib/OscarDocument -czf ... {1}), "
            "or sign off with --accept {2}: the real import then lists them in "
            "documents-details.txt, warns, and leaves them out of the restore."
            .format(DOCUMENT_PREFLIGHT_DETAILS, context, LOOSE_ARCHIVE_FILES_ACCEPT),
            accept=LOOSE_ARCHIVE_FILES_ACCEPT))
    if missing:
        findings.append(o19_preflight.finding(
            MISSING_DOCUMENTS_ACCEPT, o19_preflight.BLOCKER,
            "{0} chart attachment(s) absent from the OSCAR 19 backup".format(len(missing)),
            "See {0}. With --accept {1}, the real import attaches a PDF notice at each "
            "affected chart document.".format(DOCUMENT_PREFLIGHT_DETAILS, MISSING_DOCUMENTS_ACCEPT),
            accept=MISSING_DOCUMENTS_ACCEPT))
    if asset_gaps:
        findings.append(o19_preflight.finding(
            MISSING_EFORM_ASSETS_ACCEPT, o19_preflight.BLOCKER,
            "{0} eForm asset reference(s) absent from the OSCAR 19 backup".format(len(asset_gaps)),
            "See {0}. An eForm asks for an image, script or stylesheet that is in neither "
            "the backup's eform/images nor the packaged assets. Recover the genuine file "
            "and re-export, or sign off with --accept {1}: the real import then carries each "
            "form unchanged and creates no stand-in file, so the form opens without that "
            "asset until the clinic uploads it to the eForm Image Library."
            .format(DOCUMENT_PREFLIGHT_DETAILS, MISSING_EFORM_ASSETS_ACCEPT),
            accept=MISSING_EFORM_ASSETS_ACCEPT))
    if blocked:
        findings.append(o19_preflight.finding(
            "source-document-problems", o19_preflight.BLOCKER,
            "{0} source document or asset problem(s) require correction".format(len(blocked)),
            "See {0} and correct the source data or archive.".format(DOCUMENT_PREFLIGHT_DETAILS)))
    loose_lines = (["Files at the top level of the documents archive, outside "
                    "the context directory (never restored):"]
                   + ["  " + name for name in loose]) if loose else []
    o19import.write_private(
        details, "\n".join(loose_lines + placeholder_lines(missing)
                           + asset_gap_lines(asset_gaps) + blocked) + "\n"
        if findings else "The source attachment and asset checks found no missing files.\n")
    return findings


def service_readability_problems(query, dst_schema: str, ctx_root: str,
                                 account: str,
                                 absent_assets: Optional[Set[str]] = None) -> List[str]:
    """Open every referenced clinical file as the running service account.

    Root's successful stat in ``reconcile`` does not prove Tomcat can read
    the bytes. Send the path inventory over a pipe (never argv or logs) to
    one short-lived, unprivileged process. This is read-only and runs again
    at P7, including when P5 was marked complete on a prior invocation.

    `absent_assets` names the eForm assets signed off as absent from the
    source: one with nothing at its path has no bytes to read, and
    ``reconcile`` is what reports it. Anything that does sit there is probed.
    """
    doc_dir = os.path.join(ctx_root, "document")
    image_dir = os.path.join(ctx_root, "eform", "images")
    paths = set()
    for row in query("SELECT docfilename FROM `{0}`.document".format(dst_schema)):
        if row and row[0] and contained(doc_dir, row[0]):
            paths.add(os.path.join(doc_dir, row[0]))
    _, hrm_sql = hrm_rewrite_sql(dst_schema, os.path.dirname(ctx_root))
    for row in query(hrm_sql):
        if len(row) >= 2 and row[1]:
            name = served_name(row[1])
            if contained(doc_dir, name):
                paths.add(os.path.join(doc_dir, name))
    for row in query("SELECT form_html FROM `{0}`.eform WHERE "
                     "form_html LIKE '%oscar_image_path%'".format(dst_schema)):
        if row:
            for name in image_refs(row[0]):
                if not name or not contained(image_dir, name):
                    continue  # empty is inert; an escape is already blocking in reconcile
                if "/" in name or "\\" in name:
                    continue  # a present subdirectory asset is report-only in reconcile
                path = os.path.join(image_dir, name)
                bare = name.split("?", 1)[0] if "?" in name else ""
                if (not os.path.isfile(path) and bare
                        and os.path.isfile(os.path.join(image_dir, bare))):
                    continue  # the present bare asset makes this a report-only URL defect
                if name in (absent_assets or ()) and not os.path.lexists(path):
                    continue  # signed off as absent from the source; reconcile reports it
                paths.add(path)
    if not paths:
        return []
    script = (
        "import json, os, stat, sys\n"
        "bad = []\n"
        "for path in json.load(sys.stdin):\n"
        "    try:\n"
        "        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n"
        "        try:\n"
        "            if not stat.S_ISREG(os.fstat(fd).st_mode): raise OSError()\n"
        "            os.read(fd, 1)\n"
        "        finally: os.close(fd)\n"
        "    except OSError: bad.append(path)\n"
        "json.dump(bad, sys.stdout)\n")
    try:
        proc = subprocess.run(
            ["runuser", "-u", account, "--", "python3", "-c", script],
            input=json.dumps(sorted(paths)), text=True, capture_output=True,
            check=False, timeout=3600)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("service-account file check timed out") from exc
    if proc.returncode:
        raise RuntimeError("service-account file check failed (exit {0}): {1}"
                           .format(proc.returncode, proc.stderr.strip()[:200]))
    try:
        return json.loads(proc.stdout)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("service-account file check returned invalid data") from exc


ARCHIVE_EXPORT_README = "README.txt"


def _archive_readme(hexed: List[str]) -> str:
    """The note that makes the export readable without this source: how
    NULL, text and binary cells are written, and which columns are hex."""
    return (
        "OSCAR 19 archive export (CARLOS EMR import, phase P5)\n"
        "\n"
        "One CSV per table of the o19_archive schema: a header row of "
        "column names,\nthen one row per stored row.\n"
        "  * SQL NULL is a bare empty field; a stored empty string is a "
        "quoted \"\".\n"
        "  * Text, number and date columns are written verbatim (UTF-8).\n"
        "  * Binary columns ({0}) are written as\n"
        "    the hexadecimal digits of the stored bytes (MariaDB HEX(); "
        "decode with\n    UNHEX() or bytes.fromhex). A byte sequence that "
        "is not valid UTF-8 has no\n    verbatim text form: written as "
        "text it would be replaced by U+FFFD, and two\n    different "
        "stored values could read the same.\n"
        "\n"
        "Hex-encoded columns in this export (table.column):\n"
        "{1}\n".format(
            ", ".join(o19digest.HEXED_TYPES),
            "\n".join("  " + h for h in hexed) or "  (none)"))


def export_archive_csv(query, archive_schema: str, out_dir: str,
                       stream=None) -> List[str]:
    """Write every o19_archive table as CSV so the clinic holds a readable
    copy of everything that became archive-only. SQL NULL is told from a
    stored value by a companion `IS NULL` flag per column (the batch client
    prints both a NULL and the four-letter string NULL identically), so a
    NULL becomes an empty field and every stored text value survives
    verbatim.

    Binary columns (o19digest.HEXED_TYPES: BLOB, BINARY, VARBINARY, BIT,
    geometry) are selected through HEX(). The batch client emits those
    bytes unconverted and the reader decodes them as UTF-8 with
    replacement, so written as text every byte that is not valid UTF-8
    became U+FFFD -- lossy, and NOT injective: measured, X'FF' and X'FE'
    wrote identical CSV text. The stock O19 schema has such columns
    (sharing_document_export.document, ProviderPreference.
    encryptedMyOscarPassword), so this is not only a fork's problem. A
    README.txt beside the files says which columns are hex.

    `stream` reads one statement's rows unbuffered (o19import.
    make_row_stream); `query` is used only for the information_schema
    lookups, whose results are small and bounded. This used to page the
    rows with LIMIT/OFFSET to keep them out of memory, which re-sorted
    the whole table per window -- measured at 4x on 500k rows and growing
    with the table. Streaming holds one row at a time AND reads the table
    once."""
    os.makedirs(out_dir, mode=0o750, exist_ok=True)
    # a caller with no streaming reader (the unit tests, which drive a
    # fake `query`) still gets the buffered read: correctness is the
    # same, only the memory and the scan count differ
    rows_of = stream if stream is not None else query
    tables = [r[0] for r in query(
        "SELECT TABLE_NAME FROM information_schema.TABLES WHERE "
        "TABLE_SCHEMA = '{0}' ORDER BY TABLE_NAME".format(archive_schema))]
    lines = []
    hexed_all: List[str] = []
    for table in tables:
        # archive table names derive from the staged dump's own table
        # names: the ETL refuses names outside the identifier class before
        # it creates any of these, so a stray one here is a broken archive
        # schema, never something to improvise a file name for
        if not o19etl.IDENTIFIER_RE.match(table):
            die("archive table name {0!r} is outside the identifier class "
                "the import accepts — the archive schema was not written "
                "by this import".format(table))
        columns = [(r[0], r[1] if len(r) > 1 else "") for r in query(
            "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = '{0}' AND TABLE_NAME = '{1}' ORDER BY "
            "ORDINAL_POSITION".format(archive_schema, table))]
        cols = [c for c, _ in columns]
        if any(not o19etl.IDENTIFIER_RE.match(c) for c in cols):
            die("archive table {0} carries a column name outside the "
                "identifier class the import accepts".format(table))
        hexed = [c for c, t in columns if o19digest.is_hexed(t)]
        select = ", ".join(
            "{0}, ({1} IS NULL)".format(
                "HEX({0})".format(o19etl.ident(c)) if c in hexed
                else o19etl.ident(c), o19etl.ident(c))
            for c in cols)
        # ordered so a re-run of P5 rewrites the same file, not the same
        # rows in a different order (the clinic diffs these between
        # passes). It no longer has a second job: the read used to be
        # paged, and a total order was what gave every LIMIT/OFFSET
        # window a well-defined slice.
        order = ", ".join(str(i) for i in range(1, len(cols) * 2 + 1, 2))
        # The server compares only the first max_sort_length bytes (1 KB) of
        # a text, and most collations ignore case and accents. A table
        # without a key can hold rows that are equal so far and still
        # differ: the digest of the whole row decides their order.
        with contextlib.suppress(ValueError):  # a type that it cannot render
            order += ", " + o19digest.row_hash_expr(cols, dict(columns))
        base = "SELECT {0} FROM {1}.{2} ORDER BY {3}".format(
            select, o19etl.ident(archive_schema), o19etl.ident(table), order)
        path = os.path.join(out_dir, table + ".csv")
        # created with the final mode: the rows are archived clinical data
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        os.fchmod(fd, 0o640)  # the mode argument applies to a NEW file only
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            # QUOTE_NOTNULL (3.12+) writes SQL NULL as a bare empty field
            # and quotes every string, so a stored '' is distinguishable
            # from NULL. On an older interpreter both come out empty —
            # the archive is still complete, only that one distinction is
            # lost, which is why this degrades rather than refusing.
            quoting = getattr(csv, "QUOTE_NOTNULL", None)
            writer = (csv.writer(fh, quoting=quoting) if quoting is not None
                      else csv.writer(fh))
            writer.writerow(cols)
            width = len(cols) * 2
            written = 0
            for r in rows_of(base):
                if len(r) != width:
                    # a padded or truncated row would write a plausible
                    # but wrong archive of clinical data with no signal:
                    # for an archive-only table this file is the only
                    # copy the clinic keeps
                    die("archive table {0}: a row came back with {1} "
                        "field(s) where {2} were selected — the export "
                        "cannot be trusted; re-run P5 with --resume once "
                        "the archive schema is readable".format(
                            table, len(r), width))
                for i, col in enumerate(cols):
                    if col in hexed and r[2 * i + 1] == "0" \
                            and r[2 * i] == "NULL":
                        # MariaDB 11.8 returns SQL NULL with a warning
                        # when HEX exceeds max_allowed_packet. The
                        # companion flag proves the stored value is NOT
                        # NULL: exporting the word would lose the blob
                        # while P7 still verifies its database copies.
                        die("archive table {0}, column {1}: HEX could not "
                            "render a non-NULL binary value. The CSV "
                            "export is incomplete. Have the database "
                            "administrator increase max_allowed_packet "
                            "above twice the largest binary value in "
                            "this column, then re-run --resume; do not "
                            "hand off this export or run --cleanup."
                            .format(table, col))
                out = [None if r[i + 1] == "1" else r[i]
                       for i in range(0, width, 2)]
                writer.writerow(out)
                written += 1
        note = ""
        if hexed:
            note = " (binary column(s) written as hex: {0})".format(
                ", ".join(hexed))
            hexed_all.extend(table + "." + c for c in hexed)
        lines.append("{0}.csv: {1} row(s){2}".format(table, written, note))
    readme = os.path.join(out_dir, ARCHIVE_EXPORT_README)
    fd = os.open(readme, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    os.fchmod(fd, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(_archive_readme(hexed_all))
    return lines


# --------------------------------------------------------------------------
# P5 driver
# --------------------------------------------------------------------------

def _export_archives(ctx) -> List[str]:
    """Archive-only records need an export even without a documents tar."""
    return export_archive_csv(
        ctx["query"], ctx.get("archive_schema", "o19_archive"),
        os.path.join(ctx["state_dir"], "o19-archive-export"),
        stream=ctx.get("row_stream"))


def run_docs(ctx) -> None:
    """Execute P5. Expects ctx keys: state_dir, state, query, documents
    (tar path or None), accepted, dev_target, target_db, and the
    report/mark_done helpers from o19import."""
    from . import o19import

    state = ctx["state"]
    state_dir = ctx["state_dir"]
    query = ctx["query"]
    documents_root = ctx.get("documents_root", DOCUMENTS_ROOT)
    ctx_root = os.path.join(documents_root, TARGET_CTX)

    prev = state.get("phases", {}).get("documents", {})
    details_path = os.path.join(state_dir, "documents-details.txt")

    def private(lines):
        o19import.append_private(details_path, "\n".join(lines) + "\n")

    if ctx["documents"] is None:
        if prev.get("restored") or prev.get("restoring"):
            die("the documents tree under {0} was already restored from "
                "the tar with sha256 {1}... — --skip-documents cannot "
                "retire it; resume with that tar (reconciliation is what "
                "is left), or restore the pre-import snapshot".format(
                    ctx_root, str(prev.get("tar_sha256"))[:12]))
        if "no-documents" not in ctx["accepted"]:
            die("no documents tar and no --accept no-documents sign-off")
        warn("importing WITHOUT documents (acknowledged) — document rows "
             "will reference files that are not there")
        from . import o19billing
        billing_lines = o19billing.inventory(ctx, ctx_root)
        csv_lines = _export_archives(ctx)
        o19import.report_append(state_dir, "P5 documents",
                                "SKIPPED (no-documents acknowledged)\n"
                                "archive CSV export:\n  "
                                + "\n  ".join(csv_lines + billing_lines))
        o19import.mark_done(state_dir, state, "documents",
                            skipped="no-documents")
        return

    # one details file per pass: every step below re-itemises what it
    # finds, and this must truncate before the FIRST private() write —
    # the twins refusal below is one, and repeated attempts would
    # otherwise stack undelimited blocks in the file they cite
    o19import.write_private(details_path, "P5 documents:\n")

    # Reads only the target database, so it runs BEFORE the tar is
    # touched: two rows reaching one basename through different paths
    # would be folded onto one file by the rewrite, and the remedy this
    # names (re-export) is only reachable while the tree is untouched.
    twins = query(hrm_basename_twins_sql(ctx["target_db"]))
    if twins:
        private(["HRM report basenames reached through more than one "
                 "path (the basename rewrite cannot tell them apart):"]
                + ["{0}: {1} path(s)".format(r[0], r[1]) for r in twins
                   if len(r) >= 2])
        die("{0} HRM report name(s) are referenced through different "
            "paths by HRMDocument rows (itemised in documents-details.txt) "
            "— CARLOS keeps reports flat under document/, so rename the "
            "duplicates in the source and re-export (nothing has been "
            "restored yet)".format(len(twins)))

    tar_path = ctx["documents"]
    tar_sha = o19import.sha256_file(tar_path)
    if prev.get("skipped") == "no-documents" and prev.get("status") == "done":
        die("this import recorded --skip-documents (no-documents "
            "acknowledged) and the phase is complete; a documents tar "
            "cannot be added afterwards — restore the pre-import snapshot "
            "and start over with the tar")
    already_restored = (prev.get("tar_sha256") == tar_sha
                        and prev.get("restored"))
    # an interrupted merge (crash between the first move and the restored
    # mark): the tree holds part of the tar; the merge below is
    # idempotent for identical files, so the same tar is re-extracted
    # and completed
    resuming_merge = (prev.get("tar_sha256") == tar_sha
                      and prev.get("restoring") and not prev.get("restored"))
    if (prev.get("restored") or prev.get("restoring")) \
            and not (already_restored or resuming_merge):
        # a different tar after a restore: re-extracting over the
        # restored tree could only collide, so say exactly what to do
        die("the documents tree under {0} was already restored from a "
            "tar with sha256 {1}...; this tar differs ({2}...). To restore "
            "a different tar, restore the pre-import snapshot (or move "
            "{0} aside and recreate its skeleton) and re-run with --resume."
            .format(ctx_root, str(prev.get("tar_sha256"))[:12],
                    tar_sha[:12]))

    allow_loose = loose_files_allowed(ctx)
    try:
        # Read with loose files tolerated, as the assessment does, so the
        # refusal below can name them and the sign-off; whatever the
        # (possibly cached) inventory, the restore needs the sign-off itself.
        entries, old_ctx = (ctx.pop("document_archive", None)
                            or read_documents_archive(tar_path, allow_loose=True))
    except o19bundle.ARCHIVE_ERRORS as exc:
        private(["Cannot read the source documents tar: {0}".format(exc)])
        die("cannot read documents tar — see {0}".format(details_path))
    loose = loose_entry_files(entries)
    if loose and not allow_loose:
        private(["Files at the top level of the documents tar, outside the "
                 "context directory '{0}':".format(old_ctx)] + loose)
        die("the documents tar carries {0} file(s) at its top level, outside "
            "the context directory '{1}' (named in {2}) — rebuild the tar "
            "from the context directory, or re-run with --accept {3} to "
            "leave them out of the restore".format(
                len(loose), old_ctx, details_path, LOOSE_ARCHIVE_FILES_ACCEPT))
    if loose:
        # Extraction below writes them into the scratch directory beside
        # the context; only the context is merged and the scratch
        # directory is removed, so they never reach the documents tree.
        private(["Files at the top level of the documents tar, outside the "
                 "context directory '{0}', left out of the restore under "
                 "--accept {1}:".format(old_ctx, LOOSE_ARCHIVE_FILES_ACCEPT)]
                + loose)
        o19import.report_append(
            state_dir, "P5 documents archive",
            "{0} file(s) at the top level of the documents tar, outside the "
            "context directory, left out under --accept {1} (named in "
            "documents-details.txt)".format(len(loose), LOOSE_ARCHIVE_FILES_ACCEPT))
        warn("{0} file(s) at the top level of the documents tar, outside the "
             "context directory '{1}', are left out of the restore "
             "(acknowledged; named in documents-details.txt)".format(
                 len(loose), old_ctx))

    if not already_restored:
        incoming = os.path.join(documents_root, ".o19-incoming")
        if os.path.isdir(incoming):
            shutil.rmtree(incoming)
        os.makedirs(incoming, mode=0o700)
        log("extracting documents tar (context '{0}') ...".format(old_ctx))
        # ownership/permissions are applied by apply_ownership from the
        # host policy, never restored from the clinic's archive
        cp = run(["tar", "-xzf" if tar_path.endswith(".gz") else "-xf", tar_path,
                  "-C", incoming, "--no-same-owner",
                  "--no-same-permissions"])
        if cp.returncode != 0:
            die("documents tar extraction failed")

        def _mark_restoring():
            # recorded once the merge is past its collision scan and
            # about to move: a crash from here on is a resumable state
            # (same tar, idempotent merge), while a refusal by the scan
            # leaves no mark at all — it moved nothing
            state.setdefault("phases", {})["documents"] = {
                "status": "in-progress", "tar_sha256": tar_sha,
                "restoring": True, "old_ctx": old_ctx}
            o19import.save_state(state_dir, state)

        if resuming_merge:
            log("documents: completing the interrupted restore of the same "
                "tar (files already in place are verified, not replaced)")
        try:
            stock_lines = prepare_stock_collisions(
                os.path.join(incoming, old_ctx), ctx_root, state_dir,
                tar_sha, resume=bool(resuming_merge), private=private,
                mark_started=_mark_restoring)
            move_lines = merge_move(os.path.join(incoming, old_ctx),
                                    ctx_root,
                                    resume=bool(resuming_merge),
                                    private=private,
                                    mark_started=_mark_restoring)
        finally:
            # a refusal must not leave a second full copy of the clinic's
            # documents in the state volume
            shutil.rmtree(incoming, ignore_errors=True)
        # the tree is in place: record it NOW so a failure in any of the
        # (idempotent) steps below resumes without re-extracting
        state["phases"]["documents"] = {
            "status": "in-progress", "tar_sha256": tar_sha,
            "restored": True, "old_ctx": old_ctx}
        o19import.save_state(state_dir, state)
        o19import.report_append(state_dir, "P5 documents restore",
                                "\n".join(stock_lines + move_lines))
    else:
        log("documents: tree already restored (sha256 match) — "
            "re-running ownership repair and reconciliation")

    # every pass, not only the first (a no-op once hrm/ is gone): a
    # relocation that failed after the restore was recorded must be retried
    # on --resume rather than skipped
    # reduced to the name CARLOS serves: a row storing `sub/report.pdf`
    # reserves `report.pdf`, which is the name the relocation would put
    # an HRM report under
    claimed = claimed_document_names(query, ctx["target_db"])
    hrm_lines = relocate_hrm_reports(ctx_root, private=private,
                                     reserved=claimed)
    if hrm_lines:
        o19import.report_append(state_dir, "P5 HRM relocation",
                                "\n".join(hrm_lines))
    placeholders = {}
    source = o19import.STAGING_SCHEMA
    staged = (o19etl.schema_tables(query, source)
              if {MISSING_DOCUMENTS_ACCEPT, MISSING_EFORM_ASSETS_ACCEPT} & set(ctx["accepted"])
              else set())
    if MISSING_DOCUMENTS_ACCEPT in ctx["accepted"] and "document" in staged:
        placeholders, source_problems = document_source_gaps(
            query, source, "document", source_document_entries(entries, old_ctx))
        if source_problems:
            private(["Source document problems:"] + source_problems)
            die("source document problems need correction before placeholders can be added "
                "(see {0})".format(details_path))
        if placeholders:
            try:
                conflicts = install_placeholders(query, source, ctx["target_db"],
                                                 ctx_root, placeholders)
            except OSError as exc:
                conflicts = [str(exc)]
            if conflicts:
                private(["Source-unavailable PDFs could not be written:"] + conflicts)
                die("cannot place source-unavailable PDFs — see {0}; "
                    "resolve the listed problems and re-run with --resume".format(details_path))
            private(["Chart attachments absent from the OSCAR 19 backup:"] + placeholder_lines(placeholders))

    # every pass, not only the first: an operator who fixed the tree by
    # hand (the documented remedy) leaves root-owned files behind, and a
    # root-run reconciliation would never notice
    apply_ownership(ctx_root, ctx["dev_target"])
    update_sql, _ = hrm_rewrite_sql(ctx["target_db"], documents_root)
    query(update_sql)  # idempotent: basename into DOCUMENT_DIR

    source_assets = source_eform_asset_names(entries, old_ctx)
    packaged_assets = packaged_eform_asset_names() if not ctx["dev_target"] else set()
    asset_gaps = []
    if MISSING_EFORM_ASSETS_ACCEPT in ctx["accepted"] and "eform" in staged:
        # From the staged source and the archive, as the assessment judged
        # them: a file that failed to reach the target is not among these
        # and still fails the reconciliation below.
        asset_gaps, _escapes = eform_asset_gaps(
            query, source, "eform", source_assets | packaged_assets)
    problems, lines, private_lines = reconcile(
        query, ctx["target_db"], ctx_root,
        source_document_names(entries, old_ctx),
        source_assets, packaged_assets,
        placeholders=placeholders, absent_assets=asset_gap_pairs(asset_gaps))
    if placeholders:
        lines.append("{0} attachment(s) absent from the OSCAR 19 backup, with PDF notices "
                     "under --accept {1}; see documents-details.txt"
                     .format(len(placeholders), MISSING_DOCUMENTS_ACCEPT))
    from . import o19billing
    lines.extend(o19billing.inventory(ctx, ctx_root))
    problems.extend(o19billing.generation_file_problems(ctx, ctx_root))
    if private_lines:
        private(["P5 reconciliation notes:"] + private_lines)
    csv_lines = _export_archives(ctx)
    o19import.report_append(
        state_dir, "P5 reconciliation",
        "\n".join(lines + ["archive CSV export:"]
                  + ["  " + line for line in csv_lines]))
    if problems:
        # document names can carry patient names: itemised in the private
        # file, counted in the shareable report and on the console
        private(["P5 reconciliation failures:"] + problems)
        o19import.report_append(
            state_dir, "P5 reconciliation FAILURES",
            "{0} problem(s) — itemised in documents-details.txt "
            "(root-only)".format(len(problems)))
        die("documents reconciliation FAILED ({0} problem(s), itemised in "
            "{1}) — the clinical record must not go live with unreadable "
            "documents. If the file was in the source tar, restore its exact "
            "bytes under {2} and re-run with --resume. If it was absent "
            "from the source tar, recover the original, rebuild the tar "
            "and start again from stock. For chart attachments absent from the source tar, "
            "--resume --accept {4} can attach source-unavailable PDF notices. For an eForm "
            "image, script or stylesheet absent from the source tar, --resume --accept {5} "
            "carries the form without it and creates no file. An eForm "
            "image reference that ESCAPES eform/images is not a missing "
            "file: correct the source form, re-export the complete source "
            "set and start a fresh import from stock. "
            "A target form_html edit followed by --resume fails the P7 "
            "source-integrity check. (Disabling the form does not clear "
            "it — every eform row that mentions oscar_image_path is checked.) "
            "To start again from stock: {3}."
            .format(len(problems), details_path, ctx_root,
                    o19import.rollback_hint(state), MISSING_DOCUMENTS_ACCEPT,
                    MISSING_EFORM_ASSETS_ACCEPT))
    o19import.mark_done(state_dir, state, "documents", tar_sha256=tar_sha,
                        restored=True, loose_archive_files=len(loose),
                        placeholders=len(placeholders),
                        placeholders_sha256=placeholders_digest(placeholders) if placeholders else None,
                        missing_eform_assets=len(asset_gaps),
                        missing_eform_assets_sha256=asset_gaps_digest(asset_gaps) if asset_gaps else None)
    if placeholders:
        warn("{0} attachment(s) absent from the OSCAR 19 backup. PDF notices attached; "
             "see documents-details.txt".format(len(placeholders)))
    if asset_gaps:
        warn("{0} eForm asset reference(s) absent from the OSCAR 19 backup. The forms were "
             "carried without them and no file was created; see documents-details.txt"
             .format(len(asset_gaps)))
    if not (placeholders or asset_gaps):
        log("documents restored and reconciled clean")

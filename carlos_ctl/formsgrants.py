# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Permissions for form packages that somebody reviewed and wrote into a file.

The file usually lies beside the packages in their repository, so that a change
of it is reviewed like a change of a package:

    {"format": 1, "packages": [
     {"id": "...", "release": "1.0.0", "manifest": "<sha256 of manifest.json>",
      "sources": [], "settings": [], "addresses": [], "names": []}]}

An entry counts for exactly the package with this digest. It lists all that the
package asks for and nothing else: a package that changed was not reviewed, and
an entry that says more than its package was not read by anybody. The file gives
nothing by itself. It stands for the --grant options of one command, whose plan
still shows every single permission before anything happens.
"""

import hashlib
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Sequence

from . import formsjson
from .formsjson import FormsError, Schemas, printable
from .formspackage import Package
from .formsplan import GRANTS

_MAX_FILE = 4 << 20
_IDENTITY = frozenset({"id", "release", "manifest"})
_MEMBERS = frozenset(grant.member for grant in GRANTS)


@dataclass(frozen=True)
class Review:
    """What one entry of a file grants."""
    form: str
    release: str
    digest: str
    grants: Dict[str, FrozenSet[str]]


@dataclass(frozen=True)
class GrantsFile:
    path: str
    digest: str
    reviews: List[Review]

    def heading(self, packages: Sequence[Package]) -> str:
        """What the file does in a command with these packages, in one line."""
        named = {package.digest for package in packages}
        used = [review for review in self.reviews if review.digest in named]
        counts = [(grant, sum(len(review.grants[grant.member]) for review in used)) for grant in GRANTS]
        left = len(self.reviews) - len(used)
        return (f"{self.path} (sha256 {self.digest}) grants to {_count(len(used), 'package')}: "
                + (", ".join(_count(count, grant.name) for grant, count in counts if count) or "nothing")
                + (f". Left out: {_count(left, 'package')} that this command does not name" if left else ""))


def _count(number: int, what: str) -> str:
    return f"{number} {what}" + ("" if number == 1 else "es" if what.endswith("s") else "s")


def read(path: str, schemas: Schemas) -> GrantsFile:
    data = formsjson.read(path, _MAX_FILE)
    document = formsjson.parse(data, path)
    if not isinstance(document, dict) or document.keys() != {"format", "packages"} \
            or not isinstance(document["packages"], list) or not document["packages"]:
        raise FormsError(f'{path} must have the members "format" and "packages" with at least one package, and no other')
    for index, entry in enumerate(document["packages"]):
        for member in sorted(entry.keys() - _IDENTITY - _MEMBERS) if isinstance(entry, dict) else ():
            raise FormsError(f"{path}: /packages/{index} has the unknown member {printable(member)[:80]}")
    # An entry is a part of a policy, so the specification already says what its members may hold.
    schemas.check({**document, "generation": f"{0:014}-{0:012}", "packages": [
        {**entry, "path": "packages/form/release", "state": "active"} if isinstance(entry, dict) else entry
        for entry in document["packages"]]}, "policy", path)
    reviews = [Review(entry["id"], entry["release"], entry["manifest"],
                      {member: frozenset(entry.get(member, ())) for member in _MEMBERS})
               for entry in document["packages"]]
    if len({review.digest for review in reviews}) != len(reviews):
        raise FormsError(f"{path} names a package twice")
    return GrantsFile(path, hashlib.sha256(data).hexdigest(), reviews)


def match(files: Iterable[GrantsFile], packages: Sequence[Package]) -> Dict[str, Dict[str, FrozenSet[str]]]:
    """What the files grant to these packages, by digest. Refuses whatever was not reviewed for exactly them."""
    found: Dict[str, Dict[str, FrozenSet[str]]] = {}
    faults: List[str] = []
    for file in files:
        used = False
        for package in packages:
            reviews = [review for review in file.reviews if review.form == package.id]
            review = next((review for review in reviews if review.digest == package.digest), None)
            used = used or review is not None
            if review is None:
                faults += [f"{file.path} was reviewed for {package.id} {other.release} with the sha256 {other.digest}, "
                           f"and this package is {package.release} with the sha256 {package.digest}" for other in reviews]
                continue
            if review.release != package.release:
                faults.append(f"{file.path} calls {package.id} {package.release} the release {review.release}")
            if package.digest in found:
                faults.append(f"{package.id} {package.release} is in more than one of these files")
            for grant in GRANTS:
                faults += [f"{file.path} grants the {grant.name} {printable(key)} to {package.id}, which does not ask for it"
                           for key in sorted(review.grants[grant.member] - set(getattr(package, grant.member)))]
            found[package.digest] = review.grants
        if not used and not any(review.form == package.id for review in file.reviews for package in packages):
            faults.append(f"{file.path} names no package of this command")
    if faults:
        raise FormsError("the reviewed permissions do not fit:\n" + "\n".join(f"  {text}" for text in faults))
    return found

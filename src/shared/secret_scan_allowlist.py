# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The reviewed example values the bare-key rule skips (#2212, ADR-034 Decision 4).

``secret_scan_allowlist.toml`` lists each value by the SHA-256 digest of its exact text,
with the field names it may sit under, the repository file it comes from and a reason.
``listed`` says whether a bare secret key found on a line is one of them: its exact
value's digest is listed and the field name right before it on the line (a JSON key,
escaped or not, a YAML key or an assignment) is one of its entry's fields. A value one
character off, under another field, with no field, or after anything else is not
listed. A field name alone never matches, and a field that holds a credential word is
refused when the file loads, as is a file whose text main's scan
(``secret_scan_baseline``) flags or that holds a listed value. ``stale_entries`` names
each entry whose value does not occur in its named file, which may not be the allowlist
itself, a test, or a path that leaves the repository.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from src.shared import secret_scan_baseline as _baseline

ALLOWLIST_PATH = Path(__file__).with_name("secret_scan_allowlist.toml")
_REPO_ROOT = Path(__file__).resolve().parents[2]

_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_FIELD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A field name may not name a credential: the scan's key-name words, and ``cred``/``auth``,
# anywhere in the name; and these words as a whole ``_``- or camelCase-separated piece
# (``aws_sk``, ``hmacSig``), where a substring would refuse ordinary words (``design``).
_CREDENTIAL_WORD_RE = re.compile(r"pass|pwd|secret|contrase|token|key|cred|auth", re.I)
_CREDENTIAL_PIECES = frozenset(
    {"sk", "sak", "sig", "signature", "hmac", "salt", "otp", "pin", "jwt", "bearer",
     "session", "private", "access"}
)  # fmt: skip
_PIECE_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
# The allowlist itself and anything beside it, and the tests, are never a value's source:
# an entry could vouch for itself, or a test could plant the value it lists.
_REFUSED_SOURCES = ("src/shared/secret_scan_allowlist", "tests/")
_KEYS = frozenset({"sha256", "file", "fields", "reason"})
# The field right before a value: a whole identifier (after the line start, whitespace,
# a quote, a backslash or an opening bracket or comma), its optional quotes (escaped at
# any level), ``:`` or ``=``, and the value's optional opening quote.
_FIELD_BEFORE_RE = re.compile(
    r"(?:^|(?<=[\s{\[(,\"'\\]))(?P<field>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?:\\*[\"'])?[ \t]*[:=][ \t]*(?:\\*[\"'])?\Z"
)
# The runs ``stale_entries`` reads a file in: the bare-key rule's characters.
_RUN_RE = re.compile(r"[A-Za-z0-9/+=]+")


class Entry(NamedTuple):
    sha256: str
    file: str
    fields: tuple[str, ...]
    reason: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _credential_field(field: str) -> bool:
    """Whether ``field`` names a credential (``_CREDENTIAL_WORD_RE``, ``_CREDENTIAL_PIECES``)."""
    if _CREDENTIAL_WORD_RE.search(field):
        return True
    pieces = [p.lower() for part in field.split("_") for p in _PIECE_RE.findall(part)]
    return any(piece in _CREDENTIAL_PIECES for piece in pieces)


def _refused_source(file: str) -> bool:
    return file.startswith(_REFUSED_SOURCES)


def _entry(raw: object, number: int) -> Entry:
    where = f"{ALLOWLIST_PATH.name} entry {number}"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: not a table")
    unknown = sorted(set(raw) - _KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown keys {unknown}")
    digest = raw.get("sha256")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ValueError(f"{where}: sha256 must be a lower-case hex SHA-256 digest")
    file = raw.get("file")
    path = PurePosixPath(file) if isinstance(file, str) and file else None
    if (
        path is None
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in str(file)
        or str(file).startswith("~")
    ):
        raise ValueError(f"{where}: file must be a repository-relative path")
    if _refused_source(str(path)):
        raise ValueError(f"{where}: file may not be the allowlist itself or a test")
    fields = raw.get("fields")
    if (
        not isinstance(fields, list)
        or not fields
        or not all(isinstance(f, str) and _FIELD_RE.fullmatch(f) for f in fields)
    ):
        raise ValueError(f"{where}: fields must be a non-empty list of identifiers")
    named = [f for f in fields if _credential_field(f)]
    if named:
        raise ValueError(f"{where}: fields {named} hold a credential word")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{where}: reason must say why the value is an example")
    return Entry(digest, str(path), tuple(fields), reason)


def load(path: Path = ALLOWLIST_PATH) -> dict[str, Entry]:
    """The entries of the allowlist at ``path``, by digest; a malformed one fails, and so
    does a file whose text (an entry's reason or any field, a comment) main's scan
    flags or that holds a listed value itself: the file holds digests only."""
    text = path.read_text(encoding="utf-8")
    if _baseline.secret_findings(text):
        raise ValueError(f"{path.name}: holds text the credential scan flags")
    data = tomllib.loads(text)
    unknown = sorted(set(data) - {"values"})
    if unknown:
        raise ValueError(f"{path.name}: unknown keys {unknown}")
    entries: dict[str, Entry] = {}
    for number, raw in enumerate(data.get("values", []), start=1):
        entry = _entry(raw, number)
        if entry.sha256 in entries:
            raise ValueError(f"{path.name}: digest of entry {number} listed twice")
        entries[entry.sha256] = entry
    if any(_digest(run) in entries for run in _RUN_RE.findall(text)):
        raise ValueError(f"{path.name}: holds a listed value itself")
    return entries


_ENTRIES: dict[str, Entry] = load()


def listed(line: str, span: tuple[int, int]) -> bool:
    """Whether the bare secret key at ``span`` of ``line`` is a listed example: its
    exact value's digest is listed and the field right before it is one of its entry's
    fields."""
    if not _ENTRIES:
        return False
    entry = _ENTRIES.get(_digest(line[span[0] : span[1]]))
    if entry is None:
        return False
    m = _FIELD_BEFORE_RE.search(line, 0, span[0])
    return m is not None and m.group("field") in entry.fields


def stale_entries(entries: Iterable[Entry], root: Path = _REPO_ROOT) -> list[Entry]:
    """Each entry whose value occurs nowhere in its named file: also one whose file is
    gone, is the allowlist or a test, or resolves (through a symlink) outside ``root``."""
    stale: list[Entry] = []
    top = root.resolve()
    for entry in entries:
        path = (root / entry.file).resolve()
        source = path.relative_to(top).as_posix() if path.is_relative_to(top) else None
        readable = source is not None and not _refused_source(source) and path.is_file()
        text = path.read_text(encoding="utf-8") if readable else ""
        if entry.sha256 not in {_digest(run) for run in _RUN_RE.findall(text)}:
            stale.append(entry)
    return stale

"""Sealed snapshots of one approved canonical knowledge file (PB-011).

This module is a narrow prerequisite for the receipt-curation route. It
captures the exact bytes of one human-reviewed canonical knowledge file into
a sealed anonymous memory file, so that a later curation step can work from a
verified copy of that file instead of from the live one. It does not dispatch
anything, launch a harness, call a model, read or write a user profile, write
a file, journal an input, or touch private storage.

A sealed result is a statement about one file
---------------------------------------------

The only positive status is ``sealed``. It says that the bytes behind the
approved path were read, that they hash to the approved digest, that they
have the approved size, that they are canonical knowledge content, and that
they now sit in a sealed memory handle that nothing can rewrite. It says
nothing about anything else.

The result is deliberately narrow:

* :attr:`ContextSnapshotOutcome.dispatch_ready` is always ``False``. A
  sealed file is not an authorization to curate it, and this module makes no
  eligibility or dispatch decision.
* :attr:`ContextSnapshotOutcome.atomic_repository_snapshot` is always
  ``False``. Exactly one file is captured. The result is not an atomic
  snapshot of the repository, not a consistent view of the knowledge tree,
  and not a claim that the captured page is still the newest version of that
  page.

Approval is explicit
--------------------

The caller passes an :class:`ApprovedContextFile` that names one
repository-relative path, one SHA-256 digest and one byte size. Nothing is
discovered. The module never lists a directory, never selects an input, and
never treats a file name as consent. An approval without a digest or a size
is not expressible, so bytes that were never reviewed cannot be sealed. The
approval is the review: a human read the file, and the digest and the size
are the version that was read.

The digest is the authority on identity. A file that was replaced before its
descriptor was opened is indistinguishable from a file that was edited
earlier, and only the approved digest and size detect that.

The knowledge directory comes from the configuration
----------------------------------------------------

The knowledge directory is never chosen by the caller. The project
configuration is read, and only the project configuration, and the knowledge
directory it names is the only place a canonical page may come from. The
configuration has to satisfy the repository's own rules: the path is
relative, it stays inside the root, it names no reserved or excluded
directory, it is not a symlink, and, if it exists, it is a directory. A
configuration that does not satisfy them is refused as an invalid project
configuration, and a knowledge path that cannot be expressed as a plain
relative path, or that contains an ``inbox`` component (case-folded), is
refused as an invalid knowledge path. A missing knowledge directory is not a
configuration error: the configuration is accepted and the capture reports
the approved path as missing.

There is no caller override. A caller that wants a different knowledge
directory changes the configuration, which is the reviewed place for that
decision, and not the call site.

What may be captured
--------------------

Only canonical knowledge content inside the configured knowledge directory,
outside the inbox, may be captured. A captured file is either a canonical
page that carries the repository's frontmatter contract (``id``, ``title``,
``type``, ``status``, a lowercase slug identifier and a known type and
status) or one of the knowledge-root controls (``index.md``, ``SCHEMA.md``,
``curation-log.md``). Everything else is refused.

The inbox is refused because it holds untrusted receipts and raw drops, not
canonical knowledge. Private storage, the Git directory, dependency,
generated and vendor directories, secret-like names and curation manifests
are refused in every component of the path, case-folded, so a differently
spelled directory does not slip past the rule it belongs to. A symlink in any
component is refused rather than followed, and a file with more than one hard
link is refused, because the target of such a link is not resolvable and its
provenance is therefore ambiguous.

Sealing is not a lint result
----------------------------

A sealed page is not a clean page. The capture checks that the bytes carry
the frontmatter contract of a canonical page, and it checks nothing else
about the page. It does not run the repository lint, it does not resolve the
links inside the page, and it does not check that the page identifier is
unique in the knowledge tree. A page with a broken link or a duplicated
identifier can be sealed. Whatever route consumes the sealed bytes owns those
checks.

Isolation
---------

Only the approved file is read. The path is opened descriptor relative: the
repository root is opened once, every parent directory is opened with
``O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC`` relative to the previous descriptor, and
the final component is opened with ``O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC``. Each
step compares the identity that ``stat`` reported with the identity of the
descriptor that was actually opened, so a component that is replaced in
between is refused instead of followed. The final entry has to be a regular
file with a single link and is read within a bounded size. The entry is
checked again after the read, so a file that was replaced while it was read
is refused rather than sealed. The link count is checked again after the read
as well, so a hard link that appears while the file is read is refused
instead of sealed.

The traversal and the knowledge path rules come from private helpers of
:mod:`projectbrain.approved_snapshot` (``_read_approved`` and
``_knowledge_parts``). They are an internal contract between the two modules,
not a public API, and the shared behavior is covered by tests. There is one
implementation of the traversal, so the two capture routes cannot drift apart.

Nothing below the approved path is enumerated. The traversal opens the
approved path and nothing else, so an approved path cannot reach a file that
was not approved. The project configuration is the only other file that is
read, and only to find the knowledge directory.

Failure is closed
-----------------

Every refusal returns an outcome with a content-free reason. No raw bytes, no
page body and no other file name appears in a reason, in a manifest or in an
exception. The only way to observe the captured bytes is the sealed handle
that a successful capture returns. An unsupported platform is reported as
``unsupported`` and never falls back to a writable or an on-disk copy.

The size limit is hard. A caller cannot raise it: the effective limit is the
smaller of the requested limit and :data:`MAX_CONTEXT_BYTES`.

Known races that this primitive does not remove
-----------------------------------------------

* A file replaced *before* its descriptor is opened is indistinguishable from
  a file that was edited earlier. Only the approved digest and size detect
  that, so an approval has to carry the digest of the reviewed version.
* A replacement that reuses the inode number and lands inside the same
  filesystem timestamp tick is not detected by the metadata comparison. The
  digest comparison is the authority.
* A file rewritten in place while it is being read can yield a torn mixture
  of old and new bytes. The post-read ``fstat`` catches a changed size,
  inode or timestamp; an adversary who restores every timestamp is not
  detected by metadata alone. The digest comparison is the remaining
  authority.
* A parent directory that is replaced after the traversal was opened is not
  detected. The capture then describes the file that the approved path named
  when it was opened, which is the reviewed version, and says nothing about
  the directory that now carries that name.
* A hard link to a private file inside the repository is a regular file with
  a permitted name. Link targets are not resolved, so a file with several
  links is refused rather than inspected.
* A sealed page may still be a page that fails the repository lint, that
  contains a broken link, or that reuses an identifier of another page. The
  capture does not run those checks.
* The snapshot proves what was read. It does not prove that the page was
  reviewed, that the review was semantic, that the page is current, or that
  any harness boundary holds.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import approved_snapshot
from .approved_snapshot import ApprovedSnapshot
from .discovery import EXCLUSION_REASONS
from .errors import ProjectBrainError
from .repository import (
    CURATION_MANIFEST_PREFIX,
    EXCLUDED,
    MAX_DEPTH,
    load_config,
    secret_name,
)
from .safepath import path_is_escaping
from .validation import STATUSES, TYPES, metadata

__all__ = [
    "MAX_CONTEXT_BYTES",
    "MAX_CONTEXT_DEPTH",
    "ApprovedContextFile",
    "ContextSnapshotOutcome",
    "capture_approved_context",
]

MAX_CONTEXT_BYTES = 1_000_000

# The knowledge tree is walked by the existing status and validation code, so
# an approved path is not allowed to open a deeper chain than they would.
MAX_CONTEXT_DEPTH = MAX_DEPTH

_DIR_FLAGS = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

_CONTROL_FILES = frozenset({"index.md", "SCHEMA.md", "curation-log.md"})
_MANIFEST_PREFIX = CURATION_MANIFEST_PREFIX.casefold()
_EXCLUDED_NAMES = frozenset(
    {name.casefold() for name in EXCLUDED}
    | {name.casefold() for name in EXCLUSION_REASONS}
)


@dataclass(frozen=True)
class ApprovedContextFile:
    """Explicit human approval of one canonical knowledge file version.

    The three values belong together. A path without a digest and a size is
    not a reviewed approval, and a digest without a size does not pin the
    version either.
    """

    path: str
    digest: str
    size: int


@dataclass(frozen=True)
class ContextSnapshotOutcome:
    """Result of one capture attempt, without raw content.

    The only positive status is ``sealed``. It reports that bytes were
    sealed, not that the page may be curated, dispatched or handed to a
    model.
    """

    status: str
    path: str
    digest: str | None = None
    size: int | None = None
    reason: str = ""
    snapshot: ApprovedSnapshot | None = None

    @property
    def sealed(self) -> bool:
        """Report whether the approved bytes were sealed.

        This is a statement about bytes: the digest, the size and the
        canonical content rules matched the approval. It is not a lint
        result, it says nothing about the links inside the page, and it
        says nothing about the uniqueness of the page identifier. It is not
        an eligibility, an authorization or a currency signal.
        """
        return self.status == "sealed"

    @property
    def blocked(self) -> bool:
        return self.status in {"blocked", "unsupported"}

    @property
    def dispatch_ready(self) -> bool:
        """Report whether this outcome may be dispatched.

        It never may. Sealing one file proves which bytes were sealed and
        that they are the reviewed version of a canonical knowledge file. It
        does not prove currency, it does not authorize curation, and the
        route that consumes it owns that decision.
        """
        return False

    @property
    def atomic_repository_snapshot(self) -> bool:
        """Report whether the outcome is an atomic snapshot of the repository.

        It never is. One approved file is captured, so the result says
        nothing about any other page, about the inbox, or about a consistent
        view of the knowledge tree.
        """
        return False

    def manifest(self) -> dict[str, object]:
        return {
            "status": self.status,
            "path": self.path,
            "digest": self.digest,
            "size": self.size,
            "reason": self.reason,
            "sealed": bool(self.snapshot is not None and self.snapshot.sealed),
            "dispatch_ready": self.dispatch_ready,
            "atomic_repository_snapshot": self.atomic_repository_snapshot,
        }


def capture_approved_context(
    root: Path,
    approval: ApprovedContextFile,
    *,
    max_bytes: int = MAX_CONTEXT_BYTES,
) -> ContextSnapshotOutcome:
    """Capture one approved canonical knowledge file into a sealed snapshot.

    `approval` names one path, one digest and one size. The capture succeeds
    only when the bytes behind that path still hold that exact version, are
    canonical knowledge content inside the configured knowledge directory,
    and are outside the inbox.

    A successful capture is a sealed set of bytes. It is not a statement that
    the page may be curated, it is not a lint result, and it does not claim,
    journal or apply anything.

    The knowledge directory is the one the project configuration names. There
    is no caller override: the configuration is the only other file that is
    read, and only to find that directory.

    `max_bytes` may lower the size limit but never raise it: the effective
    limit is the smaller of the requested limit and `MAX_CONTEXT_BYTES`.
    """
    if not isinstance(approval, ApprovedContextFile):
        raise TypeError("an explicit ApprovedContextFile approval is required")
    path = approval.path if isinstance(approval.path, str) else ""
    try:
        root = Path(root)
    except (TypeError, ValueError, OSError):
        return ContextSnapshotOutcome(
            "blocked", path, reason="the repository root is invalid"
        )
    root_text = str(root)
    if "\0" in root_text or _has_surrogate(root_text):
        return ContextSnapshotOutcome(
            "blocked", path, reason="the repository root is invalid"
        )
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes < 0:
        return ContextSnapshotOutcome(
            "blocked", path, reason="the size limit is invalid"
        )
    limit = min(max_bytes, MAX_CONTEXT_BYTES)

    reason = _approval_reason(approval, limit)
    if reason:
        return ContextSnapshotOutcome("blocked", path, reason=reason)

    try:
        config = load_config(root)
    except (ProjectBrainError, OSError, ValueError, TypeError):
        return ContextSnapshotOutcome(
            "blocked", path, reason="invalid project configuration"
        )
    knowledge = _knowledge_parts(config.knowledge_path)
    if knowledge is None:
        return ContextSnapshotOutcome(
            "blocked", path, reason="the knowledge path is invalid"
        )

    reason = _path_reason(path, knowledge)
    if reason:
        return ContextSnapshotOutcome("blocked", path, reason=reason)

    if not _secure_io_supported():
        return ContextSnapshotOutcome(
            "unsupported", path,
            reason="secure directory traversal unsupported on this platform",
        )
    if not approved_snapshot.memfd_supported():
        return ContextSnapshotOutcome(
            "unsupported", path,
            reason="sealed snapshots are not supported on this platform",
        )

    parts = tuple(path.split("/"))
    data, info, read_reason = approved_snapshot._read_approved(
        root, parts, limit, require_single_link=True, recheck_entry=True
    )
    if data is None or info is None:
        return ContextSnapshotOutcome(
            "blocked", path,
            reason=read_reason or "the approved file is unavailable",
        )

    digest = hashlib.sha256(data).hexdigest()
    if digest != approval.digest:
        return ContextSnapshotOutcome(
            "blocked", path,
            reason="the approved file no longer matches the approved digest",
        )
    if len(data) != approval.size:
        return ContextSnapshotOutcome(
            "blocked", path,
            reason="the approved file no longer matches the approved size",
        )

    reason = _content_reason(data, parts[len(knowledge):])
    if reason:
        return ContextSnapshotOutcome("blocked", path, reason=reason)

    try:
        fd = approved_snapshot.sealed_bytes_fd(data)
    except OSError as exc:
        return ContextSnapshotOutcome(
            "unsupported", path, reason=_seal_reason(exc)
        )
    snapshot = ApprovedSnapshot(
        path, digest, len(data), info.st_dev, info.st_ino, fd
    )
    return ContextSnapshotOutcome(
        "sealed", path, digest, len(data), "", snapshot
    )


def _approval_reason(approval: ApprovedContextFile, limit: int) -> str:
    if not isinstance(approval.digest, str) or not _SHA256.fullmatch(approval.digest):
        return "the approved digest is invalid"
    if (
        not isinstance(approval.size, int)
        or isinstance(approval.size, bool)
        or approval.size < 0
    ):
        return "the approved size is invalid"
    if approval.size > limit:
        return "the approved file exceeds the size limit"
    return ""


def _has_surrogate(value: str) -> bool:
    """Report whether a path carries an unpaired surrogate code point.

    Such a path cannot be a name the repository created, and it survives the
    trip to the filesystem as an arbitrary byte, so it is refused instead of
    being resolved.
    """
    return any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _knowledge_parts(knowledge_path: str) -> tuple[str, ...] | None:
    """Report the knowledge directory as plain relative path components.

    The value comes from the project configuration, which already applies
    the repository's rules. They are applied here again through the shared
    validator, so that a configuration that reached this module some other
    way cannot widen the capture beyond the knowledge directory the
    repository defines. A configured path with an ``inbox`` component,
    case-folded, is refused as well: otherwise the inbox refusal below the
    knowledge directory would not apply to files inside it.
    """
    if not isinstance(knowledge_path, str):
        return None
    parts = approved_snapshot._knowledge_parts(knowledge_path)
    if parts is None:
        return None
    if any(part.casefold() == "inbox" for part in parts):
        return None
    return parts


def _path_reason(path: str, knowledge: tuple[str, ...]) -> str:
    """Report why a path may not be captured as canonical knowledge."""
    if not path or path != path.strip():
        return "the approved path is not normalized"
    if "\\" in path:
        return "the approved path is not a POSIX relative path"
    if path_is_escaping(path):
        return "the approved path escapes the repository root"
    if _has_surrogate(path):
        return "the approved path contains invalid characters"
    parts = tuple(path.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        return "the approved path is not normalized"
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return "the approved path contains control characters"
    if len(parts) <= len(knowledge) or parts[: len(knowledge)] != knowledge:
        return "the approved path is outside the configured knowledge directory"
    below = parts[len(knowledge):]
    if below[0].casefold() == "inbox":
        return "the approved path is inside the inbox"
    for part in parts:
        if part.casefold() in _EXCLUDED_NAMES or secret_name(part):
            return "the approved path is excluded"
        if part.casefold().startswith(_MANIFEST_PREFIX):
            return "the approved path is excluded"
    if len(below) - 1 > MAX_CONTEXT_DEPTH:
        return "the approved path exceeds the knowledge depth limit"
    if not path.lower().endswith(".md"):
        return "the approved file type is unknown"
    return ""


def _content_reason(data: bytes, below: tuple[str, ...]) -> str:
    """Report why captured bytes are not canonical knowledge content."""
    text_refusal = _text_refusal(data)
    if text_refusal:
        return text_refusal
    if len(below) == 1 and below[0] in _CONTROL_FILES:
        return ""
    text = data.decode("utf-8")
    try:
        meta = metadata(text)
    except ProjectBrainError:
        return "the approved file is not a canonical knowledge page"
    for key in ("id", "title", "type", "status"):
        if key not in meta:
            return "the approved file is not a canonical knowledge page"
    if not _SLUG.fullmatch(meta["id"]):
        return "the approved file is not a canonical knowledge page"
    if meta["type"] not in TYPES or meta["status"] not in STATUSES:
        return "the approved file is not a canonical knowledge page"
    return ""


def _text_refusal(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
        return "the approved file is not UTF-8 text"
    if b"\x00" in data:
        return "the approved file is binary"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "the approved file is not UTF-8 text"
    return ""


def _detect_secure_io() -> bool:
    if not all(hasattr(os, name) for name in _DIR_FLAGS):
        return False
    return (
        os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    )


_SECURE_IO_SUPPORTED = _detect_secure_io()


def _secure_io_supported() -> bool:
    return _SECURE_IO_SUPPORTED


def _seal_reason(_exc: OSError) -> str:
    return "the snapshot could not be sealed"

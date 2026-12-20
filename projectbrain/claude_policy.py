"""Strict standing-policy parsing and requested-binding preparation for Claude.

This module is preparation only. It is not a dispatch boundary. It does not
launch a child process, open a socket, read credentials or profiles, contact
an endpoint, or decide that a Claude run may proceed. No verified confinement
of the actual model or destination exists, so the objects returned here name
only the binding the caller requested and the exact policy bytes that were
pinned from an explicitly selected path. They are never proof that a future
process uses that model, provider, or endpoint.

The schema is intentionally small. One policy file has a version, exactly 1,
and a non-empty list of exact records. Each record binds one model, one
provider, and one canonical ``https://`` endpoint, optionally narrowed to one
canonical absolute project path. There are no defaults, wildcards, fallback
values, or independent model/provider/endpoint lists, so a request cannot be
assembled from values that were never recorded together. A record without a
project scope is not project-scoped; a scoped record matches only that exact
project path.

The file is read only from the path the operator selected. JSON and TOML are
accepted and the suffix selects the parser; duplicate JSON keys, unknown
fields, malformed values, unsafe URLs, and every ambiguous spelling are
refused. The pinned object records the exact source digest, path, and file
identity. Preparation and every later revalidation re-read that same path,
refuse when the bytes, identity, or entry changed or disappeared, and
re-parse the pinned bytes to refuse records that do not match them.

Each path component is opened relative to the previous directory descriptor
with symlink refusal, so a symlink in any parent component is not followed.
This is not a lock or freeze: under the trusted same-UID assumption a
same-UID process can still replace an entry or parent directory between
operations, and revalidation checks only at the moment it runs.

Every failure is content-free: errors never include policy values, raw bytes,
or exception text from a parser. The schema carries no secret values, so
successful manifests include the pinned policy records and requested binding
values; failures never echo them, and no caller-supplied value is echoed in
an error either.

Per-input and digest consent is separate. Approving this standing policy does
not approve any inbox input, receipt, snapshot, context file, or digest, and
this module does not read or change the existing input guard.
"""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import os
import re
import stat as stat_module
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ProjectBrainError
from .repository import control_format_characters

__all__ = [
    "MAX_ENDPOINT_LENGTH",
    "MAX_MODEL_LENGTH",
    "MAX_POLICY_BYTES",
    "MAX_PROJECT_LENGTH",
    "MAX_PROVIDER_LENGTH",
    "MAX_RECORDS",
    "POLICY_VERSION",
    "SUPPORTED_SUFFIXES",
    "TRANSPORTS",
    "ClaudePolicyError",
    "PolicyIdentity",
    "PolicyRecord",
    "PreparedBinding",
    "RequestedBinding",
    "StandingPolicy",
    "canonical_endpoint",
    "canonical_https_endpoint",
    "canonical_local_endpoint",
    "load_standing_policy",
    "prepare_binding",
]

POLICY_VERSION = 1
MAX_POLICY_BYTES = 1_000_000
MAX_RECORDS = 1_000
MAX_MODEL_LENGTH = 200
MAX_PROVIDER_LENGTH = 100
MAX_ENDPOINT_LENGTH = 2_048
MAX_PROJECT_LENGTH = 4_096
SUPPORTED_SUFFIXES = frozenset({".json", ".toml"})

_READ_CHUNK = 65_536
_PLATFORM_ERROR = "standing policy cannot be opened safely on this platform"
_OPEN = os.open
_STAT = os.stat
_TOP_LEVEL_FIELDS = frozenset({"version", "records"})
_RECORD_FIELDS = frozenset({"model", "provider", "endpoint", "project", "transport"})
_REQUIRED_RECORD_FIELDS = frozenset({"model", "provider", "endpoint"})
TRANSPORTS = ("https", "local-http")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MODEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:+@-]*[A-Za-z0-9])?")
_PROVIDER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~+@:-]+")
_MODEL_DEFAULTS = frozenset({
    "default",
    "auto",
    "any",
    "all",
    "inherit",
    "inherited",
    "latest",
})
_PROVIDER_DEFAULTS = frozenset({
    "default",
    "auto",
    "any",
    "all",
    "inherit",
    "inherited",
})


class ClaudePolicyError(ProjectBrainError):
    """Content-free refusal from policy loading, preparation, or revalidation."""


class _MalformedJSON(Exception):
    """Internal marker for duplicate-key JSON input."""


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(char) <= 0xDFFF for char in value)


def _has_unsafe_text(value: str) -> bool:
    if control_format_characters(value) or _has_surrogate(value):
        return True
    return any(char.isspace() for char in value)


def _check_text(value: object, maximum: int, message: str) -> str:
    if type(value) is not str or not value or len(value) > maximum:
        raise ClaudePolicyError(message)
    if _has_unsafe_text(value):
        raise ClaudePolicyError(message)
    return value


def _validate_model(value: object) -> str:
    text = _check_text(value, MAX_MODEL_LENGTH, "standing policy model is invalid")
    if text.casefold() in _MODEL_DEFAULTS:
        raise ClaudePolicyError("standing policy model must be explicit")
    if not _MODEL.fullmatch(text):
        raise ClaudePolicyError("standing policy model is invalid")
    return text


def _validate_provider(value: object) -> str:
    text = _check_text(value, MAX_PROVIDER_LENGTH, "standing policy provider is invalid")
    if text.casefold() in _PROVIDER_DEFAULTS:
        raise ClaudePolicyError("standing policy provider must be explicit")
    if not _PROVIDER.fullmatch(text):
        raise ClaudePolicyError("standing policy provider is invalid")
    return text


def _check_project_text(value: object) -> str:
    if type(value) is not str or not value or len(value) > MAX_PROJECT_LENGTH:
        raise ClaudePolicyError("standing policy project is invalid")
    if (
        control_format_characters(value)
        or _has_surrogate(value)
        or any(char.isspace() and char != " " for char in value)
    ):
        raise ClaudePolicyError("standing policy project is invalid")
    return value


def _validate_project(value: object) -> str:
    text = _check_project_text(value)
    if text == "/" or not text.startswith("/") or text.endswith("/"):
        raise ClaudePolicyError("standing policy project is invalid")
    if "//" in text or "\\" in text or "*" in text:
        raise ClaudePolicyError("standing policy project is invalid")
    parts = text[1:].split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ClaudePolicyError("standing policy project is invalid")
    return text


def _canonical_host(host_raw: str) -> str:
    if not host_raw or len(host_raw) > 253:
        raise ClaudePolicyError("standing policy endpoint host is invalid")
    host = host_raw.lower()
    if all(char.isdigit() or char == "." for char in host):
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            raise ClaudePolicyError("standing policy endpoint host is invalid") from None
        return str(address)
    if host.endswith("."):
        raise ClaudePolicyError("standing policy endpoint host is invalid")
    labels = host.split(".")
    if any(not label or len(label) > 63 for label in labels):
        raise ClaudePolicyError("standing policy endpoint host is invalid")
    if any(_HOST_LABEL.fullmatch(label) is None for label in labels):
        raise ClaudePolicyError("standing policy endpoint host is invalid")
    return host


def canonical_https_endpoint(value: object) -> str:
    """Return one canonical https endpoint or raise a content-free refusal.

    The accepted form has an ``https`` scheme, no userinfo, query, fragment,
    wildcard, percent escape, backslash, whitespace, trailing slash, empty or
    dot path segment, or non-canonical port. The host is lowercased and an
    IPv4 or IPv6 literal is canonicalized. A default ``:443`` port is omitted.
    """
    text = _check_text(value, MAX_ENDPOINT_LENGTH, "standing policy endpoint is invalid")
    if any(char in text for char in "\\*?#%"):
        raise ClaudePolicyError("standing policy endpoint is unsafe")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ClaudePolicyError("standing policy endpoint is invalid") from None
    if parts.scheme != "https" or not parts.netloc:
        raise ClaudePolicyError("standing policy endpoint must be https")
    if parts.query or parts.fragment or "@" in parts.netloc:
        raise ClaudePolicyError("standing policy endpoint is unsafe")
    if parts.username is not None or parts.password is not None:
        raise ClaudePolicyError("standing policy endpoint is unsafe")

    netloc = parts.netloc
    port_text: str | None = None
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1:
            raise ClaudePolicyError("standing policy endpoint host is invalid")
        host_inner = netloc[1:end]
        rest = netloc[end + 1 :]
        if rest and (not rest.startswith(":") or ":" in rest[1:]):
            raise ClaudePolicyError("standing policy endpoint host is invalid")
        if rest.startswith(":"):
            port_text = rest[1:]
        try:
            address = ipaddress.IPv6Address(host_inner)
        except ValueError:
            raise ClaudePolicyError("standing policy endpoint host is invalid") from None
        host_text = f"[{address.compressed}]"
    else:
        if netloc.count(":") > 1:
            raise ClaudePolicyError("standing policy endpoint host is invalid")
        if ":" in netloc:
            host_raw, port_text = netloc.rsplit(":", 1)
        else:
            host_raw = netloc
        host_text = _canonical_host(host_raw)

    port_out = ""
    if port_text is not None:
        if not port_text or len(port_text) > 5 or not port_text.isdigit():
            raise ClaudePolicyError("standing policy endpoint port is invalid")
        if port_text.startswith("0"):
            raise ClaudePolicyError("standing policy endpoint port is invalid")
        port = int(port_text)
        if not 1 <= port <= 65_535:
            raise ClaudePolicyError("standing policy endpoint port is invalid")
        if port != 443:
            port_out = f":{port}"

    path = parts.path
    if path:
        if not path.startswith("/") or path == "/" or path.endswith("/"):
            raise ClaudePolicyError("standing policy endpoint path is invalid")
        segments = path[1:].split("/")
        if any(
            not segment
            or segment in {".", ".."}
            or _PATH_SEGMENT.fullmatch(segment) is None
            for segment in segments
        ):
            raise ClaudePolicyError("standing policy endpoint path is invalid")

    return f"https://{host_text}{port_out}{path}"


def canonical_local_endpoint(value: object) -> str:
    """Return one canonical plaintext private-network endpoint or refuse.

    Plaintext is allowed only to an IPv4 or IPv6 literal that is loopback,
    private, or link-local, with an explicit port. A public address, a host
    name, a query, a fragment, userinfo, a wildcard or a non-canonical port
    or path is refused. The operator opts in per policy record with
    ``transport = "local-http"``; a plaintext peer is not authenticated.
    """
    text = _check_text(value, MAX_ENDPOINT_LENGTH, "standing policy endpoint is invalid")
    if any(char in text for char in "\\*?#%"):
        raise ClaudePolicyError("standing policy endpoint is unsafe")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ClaudePolicyError("standing policy endpoint is invalid") from None
    if parts.scheme != "http" or not parts.netloc:
        raise ClaudePolicyError("local endpoint must be http")
    if parts.query or parts.fragment or "@" in parts.netloc:
        raise ClaudePolicyError("standing policy endpoint is unsafe")
    if parts.username is not None or parts.password is not None:
        raise ClaudePolicyError("standing policy endpoint is unsafe")

    netloc = parts.netloc
    if netloc.startswith("["):
        end = netloc.find("]")
        if end == -1 or not netloc[end + 1 :].startswith(":"):
            raise ClaudePolicyError("local endpoint requires an IPv6 literal and port")
        host_inner = netloc[1:end]
        port_text = netloc[end + 2 :]
        try:
            address = ipaddress.IPv6Address(host_inner)
        except ValueError:
            raise ClaudePolicyError("local endpoint must be a literal IP address") from None
        host_text = f"[{address.compressed}]"
    else:
        if netloc.count(":") != 1:
            raise ClaudePolicyError("local endpoint requires an explicit port")
        host_raw, port_text = netloc.rsplit(":", 1)
        try:
            address = ipaddress.IPv4Address(host_raw)
        except ValueError:
            raise ClaudePolicyError("local endpoint must be a literal IP address") from None
        if str(address) != host_raw:
            raise ClaudePolicyError("standing policy endpoint host is invalid")
        host_text = str(address)
    if not (
        address.is_loopback
        or address.is_private
        or address.is_link_local
    ):
        raise ClaudePolicyError("local endpoint must be a private or loopback address")
    if not port_text or len(port_text) > 5 or not port_text.isdigit():
        raise ClaudePolicyError("standing policy endpoint port is invalid")
    if port_text.startswith("0"):
        raise ClaudePolicyError("standing policy endpoint port is invalid")
    port = int(port_text)
    if not 1 <= port <= 65_535:
        raise ClaudePolicyError("standing policy endpoint port is invalid")
    path = parts.path
    if path:
        if not path.startswith("/") or path == "/" or path.endswith("/"):
            raise ClaudePolicyError("standing policy endpoint path is invalid")
        segments = path[1:].split("/")
        if any(
            not segment
            or segment in {".", ".."}
            or _PATH_SEGMENT.fullmatch(segment) is None
            for segment in segments
        ):
            raise ClaudePolicyError("standing policy endpoint path is invalid")
    return f"http://{host_text}:{port}{path}"


def canonical_endpoint(value: object, transport: object = "https") -> str:
    """Return a canonical endpoint for the selected transport."""
    if transport == "https":
        return canonical_https_endpoint(value)
    if transport == "local-http":
        return canonical_local_endpoint(value)
    raise ClaudePolicyError("standing policy transport is invalid")


@dataclass(frozen=True)
class PolicyRecord:
    """One exact model, provider, transport and canonical endpoint binding."""

    model: str
    provider: str
    endpoint: str
    project: str | None = None
    transport: str = "https"

    def __post_init__(self) -> None:
        object.__setattr__(self, "model", _validate_model(self.model))
        object.__setattr__(self, "provider", _validate_provider(self.provider))
        if self.transport not in TRANSPORTS:
            raise ClaudePolicyError("standing policy transport is invalid")
        object.__setattr__(
            self,
            "endpoint",
            canonical_endpoint(self.endpoint, self.transport),
        )
        if self.project is not None:
            object.__setattr__(self, "project", _validate_project(self.project))


@dataclass(frozen=True)
class RequestedBinding:
    """One exactly requested binding, never proof of an actual endpoint."""

    model: str
    provider: str
    endpoint: str
    project: str | None = None
    transport: str = "https"

    def __post_init__(self) -> None:
        object.__setattr__(self, "model", _validate_model(self.model))
        object.__setattr__(self, "provider", _validate_provider(self.provider))
        if self.transport not in TRANSPORTS:
            raise ClaudePolicyError("standing policy transport is invalid")
        object.__setattr__(
            self,
            "endpoint",
            canonical_endpoint(self.endpoint, self.transport),
        )
        if self.project is not None:
            object.__setattr__(self, "project", _validate_project(self.project))

    def manifest(self) -> dict[str, object]:
        return {
            "model": self.model,
            "provider": self.provider,
            "endpoint": self.endpoint,
            "project": self.project,
            "transport": self.transport,
        }


@dataclass(frozen=True)
class PolicyIdentity:
    """The pinned path and file identity of one policy read."""

    path: str
    device: int
    inode: int
    size: int
    mode: int
    mtime_ns: int
    ctime_ns: int

    def __post_init__(self) -> None:
        if (
            type(self.path) is not str
            or not self.path.startswith("/")
            or "\x00" in self.path
        ):
            raise ClaudePolicyError("standing policy identity is invalid")
        for value in (
            self.device,
            self.inode,
            self.size,
            self.mode,
            self.mtime_ns,
            self.ctime_ns,
        ):
            if type(value) is not int or value < 0:
                raise ClaudePolicyError("standing policy identity is invalid")

    def manifest(self) -> dict[str, object]:
        return {
            "path": self.path,
            "device": self.device,
            "inode": self.inode,
            "size": self.size,
            "mode": self.mode,
            "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns,
        }


@dataclass(frozen=True)
class StandingPolicy:
    """One pinned policy read: exact digest, identity, and validated records."""

    path: str
    digest: str
    identity: PolicyIdentity
    records: tuple[PolicyRecord, ...]
    version: int = POLICY_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != POLICY_VERSION:
            raise ClaudePolicyError("unsupported standing policy version")
        if type(self.digest) is not str or _SHA256.fullmatch(self.digest) is None:
            raise ClaudePolicyError("standing policy digest is invalid")
        if not isinstance(self.identity, PolicyIdentity):
            raise ClaudePolicyError("standing policy identity is invalid")
        if self.path != self.identity.path:
            raise ClaudePolicyError("standing policy identity is invalid")
        if type(self.records) is not tuple or not self.records:
            raise ClaudePolicyError("standing policy records are invalid")
        if any(not isinstance(record, PolicyRecord) for record in self.records):
            raise ClaudePolicyError("standing policy records are invalid")
        if len(self.records) > MAX_RECORDS:
            raise ClaudePolicyError("standing policy has too many records")

    def manifest(self) -> dict[str, object]:
        return {
            "version": self.version,
            "digest": self.digest,
            "identity": self.identity.manifest(),
            "records": [record.__dict__ for record in self.records],
        }

    def revalidate(self) -> None:
        """Re-read the pinned path and refuse unless bytes, identity, and records match."""
        path = Path(self.path)
        data, identity = _read_policy_bytes(path)
        digest = hashlib.sha256(data).hexdigest()
        if digest != self.digest or identity != self.identity:
            raise ClaudePolicyError("standing policy changed since it was pinned")
        if _parse_policy_bytes(data, path.suffix) != self.records:
            raise ClaudePolicyError(
                "standing policy records do not match the pinned bytes"
            )


@dataclass(frozen=True)
class PreparedBinding:
    """A requested binding that exactly matches one pinned policy record.

    This object is not dispatch authorization and has no ready or authorized
    flag. Revalidate it before any later use; the policy is read again and
    must still match the pinned digest, identity, and exact record.
    """

    policy: StandingPolicy
    requested: RequestedBinding

    def __post_init__(self) -> None:
        if not isinstance(self.policy, StandingPolicy):
            raise ClaudePolicyError("prepared binding policy is invalid")
        if not isinstance(self.requested, RequestedBinding):
            raise ClaudePolicyError("prepared binding request is invalid")

    @property
    def policy_digest(self) -> str:
        return self.policy.digest

    @property
    def policy_identity(self) -> PolicyIdentity:
        return self.policy.identity

    def manifest(self) -> dict[str, object]:
        return {
            "policy_version": self.policy.version,
            "policy_digest": self.policy.digest,
            "policy_identity": self.policy.identity.manifest(),
            "requested": self.requested.manifest(),
        }

    def revalidate(self) -> None:
        """Revalidate the pinned policy and exact record before later use."""
        self.policy.revalidate()
        if _matching_record(self.policy, self.requested) is None:
            raise ClaudePolicyError(
                "standing policy no longer contains the requested binding"
            )


def _matching_record(
    policy: StandingPolicy, requested: RequestedBinding
) -> PolicyRecord | None:
    for record in policy.records:
        if record.model != requested.model:
            continue
        if record.provider != requested.provider:
            continue
        if record.endpoint != requested.endpoint:
            continue
        if record.transport != requested.transport:
            continue
        if record.project is not None and record.project != requested.project:
            continue
        return record
    return None


def _absolute_policy_path(path: object) -> Path:
    if not isinstance(path, Path):
        raise ClaudePolicyError("standing policy path must be a pathlib.Path")
    try:
        raw = os.fspath(path)
    except TypeError:
        raise ClaudePolicyError("standing policy path is invalid") from None
    if type(raw) is not str or "\x00" in raw:
        raise ClaudePolicyError("standing policy path is invalid")
    try:
        absolute = Path(os.path.abspath(raw))
    except (OSError, TypeError, ValueError):
        raise ClaudePolicyError("standing policy path is invalid") from None
    if "\x00" in str(absolute):
        raise ClaudePolicyError("standing policy path is invalid")
    return absolute


def _required_open_flag(name: str) -> int:
    value = getattr(os, name, None)
    if type(value) is not int or value <= 0:
        raise ClaudePolicyError(_PLATFORM_ERROR)
    return value


def _supports(function: object, capability: str) -> bool:
    supported = getattr(os, capability, None)
    if not isinstance(supported, (set, frozenset)):
        return False
    return function in supported


def _require_open_capabilities() -> None:
    if not (
        _supports(_OPEN, "supports_dir_fd")
        and _supports(_STAT, "supports_dir_fd")
        and _supports(_STAT, "supports_follow_symlinks")
    ):
        raise ClaudePolicyError(_PLATFORM_ERROR)


def _safe_open(*args: object, **kwargs: object) -> int:
    try:
        return os.open(*args, **kwargs)
    except NotImplementedError:
        raise ClaudePolicyError(_PLATFORM_ERROR) from None


def _safe_stat(*args: object, **kwargs: object) -> os.stat_result:
    try:
        return os.stat(*args, **kwargs)
    except NotImplementedError:
        raise ClaudePolicyError(_PLATFORM_ERROR) from None


def _open_policy_file(absolute: Path) -> tuple[int, int, str]:
    parts = absolute.parts
    if not parts or parts[0] != os.sep or len(parts) < 2:
        raise ClaudePolicyError("standing policy path is invalid")

    _require_open_capabilities()
    directory_flags = (
        os.O_RDONLY
        | _required_open_flag("O_DIRECTORY")
        | getattr(os, "O_CLOEXEC", 0)
    )
    nofollow = _required_open_flag("O_NOFOLLOW")
    try:
        dir_fd = _safe_open(os.sep, directory_flags)
    except OSError:
        raise ClaudePolicyError("standing policy cannot be read") from None

    try:
        for component in parts[1:-1]:
            try:
                child_fd = _safe_open(
                    component, directory_flags | nofollow, dir_fd=dir_fd
                )
            except FileNotFoundError:
                raise ClaudePolicyError("standing policy does not exist") from None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ClaudePolicyError(
                        "standing policy path must not contain symlinks"
                    ) from None
                if exc.errno == errno.ENOTDIR:
                    try:
                        entry = _safe_stat(
                            component, dir_fd=dir_fd, follow_symlinks=False
                        )
                    except OSError:
                        raise ClaudePolicyError(
                            "standing policy path cannot be inspected"
                        ) from None
                    if stat_module.S_ISLNK(entry.st_mode):
                        raise ClaudePolicyError(
                            "standing policy path must not contain symlinks"
                        ) from None
                    raise ClaudePolicyError(
                        "standing policy path cannot be inspected"
                    ) from None
                raise ClaudePolicyError("standing policy cannot be read") from None
            os.close(dir_fd)
            dir_fd = child_fd

        file_flags = os.O_RDONLY | nofollow
        for name in ("O_CLOEXEC", "O_NONBLOCK"):
            file_flags |= getattr(os, name, 0)
        try:
            file_fd = _safe_open(parts[-1], file_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            raise ClaudePolicyError("standing policy does not exist") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ClaudePolicyError(
                    "standing policy path must not contain symlinks"
                ) from None
            raise ClaudePolicyError("standing policy cannot be read") from None
    except BaseException:
        os.close(dir_fd)
        raise
    return file_fd, dir_fd, parts[-1]


def _read_policy_bytes(path: Path) -> tuple[bytes, PolicyIdentity]:
    absolute = _absolute_policy_path(path)
    fd, dir_fd, name = _open_policy_file(absolute)
    try:
        try:
            first = os.fstat(fd)
            if not stat_module.S_ISREG(first.st_mode):
                raise ClaudePolicyError("standing policy must be a regular file")
            if first.st_nlink != 1:
                raise ClaudePolicyError("standing policy must have a single hard link")
            if first.st_size > MAX_POLICY_BYTES:
                raise ClaudePolicyError("standing policy exceeds the supported size")

            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, _READ_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_POLICY_BYTES:
                    raise ClaudePolicyError(
                        "standing policy exceeds the supported size"
                    )
                chunks.append(chunk)
            data = b"".join(chunks)

            second = os.fstat(fd)
        except OSError:
            raise ClaudePolicyError("standing policy cannot be read") from None
        finally:
            os.close(fd)

        if (
            first.st_dev != second.st_dev
            or first.st_ino != second.st_ino
            or first.st_size != second.st_size
            or first.st_mode != second.st_mode
            or first.st_nlink != second.st_nlink
            or first.st_mtime_ns != second.st_mtime_ns
            or first.st_ctime_ns != second.st_ctime_ns
            or len(data) != second.st_size
        ):
            raise ClaudePolicyError("standing policy changed while it was read")

        try:
            current = _safe_stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise ClaudePolicyError("standing policy changed while it was read") from None
        if (
            not stat_module.S_ISREG(current.st_mode)
            or current.st_dev != second.st_dev
            or current.st_ino != second.st_ino
            or current.st_size != second.st_size
            or current.st_mode != second.st_mode
            or current.st_mtime_ns != second.st_mtime_ns
            or current.st_ctime_ns != second.st_ctime_ns
        ):
            raise ClaudePolicyError("standing policy changed while it was read")
    finally:
        os.close(dir_fd)

    identity = PolicyIdentity(
        path=str(absolute),
        device=second.st_dev,
        inode=second.st_ino,
        size=len(data),
        mode=stat_module.S_IMODE(second.st_mode),
        mtime_ns=second.st_mtime_ns,
        ctime_ns=second.st_ctime_ns,
    )
    return data, identity


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _MalformedJSON()
        result[key] = value
    return result


def _reject_constant(_token: str) -> object:
    raise _MalformedJSON()


def _parse_json(text: str) -> object:
    try:
        return json.loads(
            text,
            object_pairs_hook=_object_without_duplicates,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, _MalformedJSON, ValueError, RecursionError):
        raise ClaudePolicyError("standing policy is malformed JSON") from None


def _parse_toml(text: str) -> object:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError, RecursionError, TypeError):
        raise ClaudePolicyError("standing policy is malformed TOML") from None


def _validate_records(data: object) -> tuple[PolicyRecord, ...]:
    if type(data) is not dict:
        raise ClaudePolicyError("standing policy must be an object")
    unknown = set(data) - _TOP_LEVEL_FIELDS
    if unknown:
        raise ClaudePolicyError("standing policy has unknown fields")
    if "version" not in data:
        raise ClaudePolicyError("standing policy requires version = 1")
    if type(data["version"]) is not int or data["version"] != POLICY_VERSION:
        raise ClaudePolicyError("unsupported standing policy version")
    if "records" not in data:
        raise ClaudePolicyError("standing policy requires records")
    raw_records = data["records"]
    if type(raw_records) is not list:
        raise ClaudePolicyError("standing policy records must be a list")
    if not raw_records:
        raise ClaudePolicyError("standing policy records must not be empty")
    if len(raw_records) > MAX_RECORDS:
        raise ClaudePolicyError("standing policy has too many records")

    records: list[PolicyRecord] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for entry in raw_records:
        if type(entry) is not dict:
            raise ClaudePolicyError("standing policy record must be an object")
        unknown = set(entry) - _RECORD_FIELDS
        if unknown:
            raise ClaudePolicyError("standing policy record has unknown fields")
        missing = _REQUIRED_RECORD_FIELDS - set(entry)
        if missing:
            raise ClaudePolicyError("standing policy record is missing required fields")
        project = entry.get("project")
        if "project" in entry and type(project) is not str:
            raise ClaudePolicyError("standing policy project is invalid")
        transport = entry.get("transport", "https")
        if type(transport) is not str:
            raise ClaudePolicyError("standing policy transport is invalid")
        record = PolicyRecord(
            model=entry["model"],
            provider=entry["provider"],
            endpoint=entry["endpoint"],
            project=project,
            transport=transport,
        )
        key = (
            record.model,
            record.provider,
            record.endpoint,
            record.project,
            record.transport,
        )
        if key in seen:
            raise ClaudePolicyError("standing policy has duplicate records")
        seen.add(key)
        records.append(record)
    return tuple(records)


def _parse_policy_bytes(data: bytes, suffix: str) -> tuple[PolicyRecord, ...]:
    if suffix not in SUPPORTED_SUFFIXES:
        raise ClaudePolicyError("standing policy must be a .json or .toml file")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ClaudePolicyError("standing policy is not UTF-8 text") from None
    if text.startswith("\ufeff"):
        raise ClaudePolicyError("standing policy must not start with a byte order mark")
    if suffix == ".json":
        parsed = _parse_json(text)
    else:
        parsed = _parse_toml(text)
    return _validate_records(parsed)


def load_standing_policy(path: Path) -> StandingPolicy:
    """Read and strictly parse one operator-selected JSON or TOML policy path."""
    absolute = _absolute_policy_path(path)
    if absolute.suffix not in SUPPORTED_SUFFIXES:
        raise ClaudePolicyError("standing policy must be a .json or .toml file")

    data, identity = _read_policy_bytes(absolute)
    records = _parse_policy_bytes(data, absolute.suffix)
    digest = hashlib.sha256(data).hexdigest()
    return StandingPolicy(
        path=str(absolute),
        digest=digest,
        identity=identity,
        records=records,
    )


def prepare_binding(
    policy: StandingPolicy, requested: RequestedBinding
) -> PreparedBinding:
    """Prepare a requested binding that exactly matches one pinned record.

    The policy is revalidated first, matching is exact over the whole record
    tuple rather than a Cartesian product of fields, and a missing or
    mismatched binding is refused. The result is a requested binding only,
    never dispatch authorization or proof of the actual endpoint.
    """
    if not isinstance(policy, StandingPolicy):
        raise ClaudePolicyError("standing policy is invalid")
    if not isinstance(requested, RequestedBinding):
        raise ClaudePolicyError("requested binding is invalid")
    policy.revalidate()
    if _matching_record(policy, requested) is None:
        raise ClaudePolicyError(
            "requested binding is not present in the standing policy"
        )
    return PreparedBinding(policy=policy, requested=requested)

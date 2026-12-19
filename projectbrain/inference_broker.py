"""Single-use bounded HTTP inference broker for synthetic, offline research.

The broker is the network half of the PB-006 isolation work: it accepts
exactly one inference request over a pipe, checks it against an explicitly
pinned policy, and forwards at most one request to a pinned upstream
endpoint.

It is not a model client. It never selects a provider, never reads a
credential, never follows a redirect, never logs request or response data,
and never resolves a name to reach the upstream. The operator pins the
upstream address, port, path, and model before the broker accepts anything,
and the pinned connect address must be an IP literal.

The connect address and the `Host` header are separate pins. The broker
always connects to the pinned numeric address, and the `Host` header it
sends upstream is a fixed operator-approved authority that is never derived
from the caller's request. The client must present one explicitly
allowlisted authority, matched exactly. An upstream that routes on `Host`
can therefore be reached by its approved name without letting the caller
choose the upstream origin.

The broker proves request shape, single-use budget, framing, and bounds. It
does not prove that the upstream is a model, that the upstream is trusted,
that the peer on the pipe is contained, or that the approved snapshot is
race-safe. The upstream transport is plain HTTP and the broker verifies no
server identity, so a pinned upstream must be a trusted local endpoint.
Those limits stay unproven here and must not be read as a production
guarantee.

A body the JSON parser cannot handle, a deeply nested one that exhausts
the parser stack included, is refused like any other malformed body. The
parser is never a way out of the broker, and a refused body never reserves
the upstream request slot.
"""

from __future__ import annotations

import email.parser
import email.policy
import http.client
import ipaddress
import json
import os
import re
import select
import threading
import time
from dataclasses import dataclass

__all__ = [
    "ALLOWED_METHOD",
    "DEFAULT_DEADLINE_SECONDS",
    "MAX_BODY_BYTES",
    "MAX_HEADERS",
    "MAX_HEAD_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_UPSTREAM_REQUESTS",
    "REASON_BODY_TOO_LARGE",
    "REASON_BUDGET_EXHAUSTED",
    "REASON_CREDENTIALS_REJECTED",
    "REASON_DEADLINE_EXCEEDED",
    "REASON_EXPECT_REJECTED",
    "REASON_HOST_NOT_ALLOWED",
    "REASON_INVALID_CONTENT_LENGTH",
    "REASON_INVALID_JSON",
    "REASON_MALFORMED",
    "REASON_MEDIA_TYPE",
    "REASON_METHOD_NOT_ALLOWED",
    "REASON_MODEL_NOT_ALLOWED",
    "REASON_PATH_NOT_ALLOWED",
    "REASON_STREAMING_REJECTED",
    "REASON_TRAILING_BYTES",
    "REASON_TRANSFER_ENCODING_REJECTED",
    "REASON_UPSTREAM_INVALID",
    "REASON_UPSTREAM_REDIRECT_REJECTED",
    "REASON_UPSTREAM_TOO_LARGE",
    "REASON_UPSTREAM_UNAVAILABLE",
    "Broker",
    "BrokerOutcome",
    "BrokerPolicy",
]

ALLOWED_METHOD = "POST"

MAX_HEAD_BYTES = 16_384
MAX_BODY_BYTES = 262_144
MAX_RESPONSE_BYTES = 1_048_576
MAX_HEADERS = 64
MAX_UPSTREAM_REQUESTS = 1
DEFAULT_DEADLINE_SECONDS = 30.0
MAX_DEADLINE_SECONDS = 300.0

REASON_MALFORMED = "malformed request"
REASON_METHOD_NOT_ALLOWED = "method not allowed"
REASON_PATH_NOT_ALLOWED = "path not allowed"
REASON_HOST_NOT_ALLOWED = "host not allowed"
REASON_TRANSFER_ENCODING_REJECTED = "transfer encoding rejected"
REASON_INVALID_CONTENT_LENGTH = "invalid content length"
REASON_TRAILING_BYTES = "trailing bytes after body"
REASON_BODY_TOO_LARGE = "request body too large"
REASON_HEAD_TOO_LARGE = "request headers too large"
REASON_MEDIA_TYPE = "unsupported media type"
REASON_EXPECT_REJECTED = "expect header rejected"
REASON_CREDENTIALS_REJECTED = "credential header rejected"
REASON_INVALID_JSON = "invalid json body"
REASON_MODEL_NOT_ALLOWED = "model not allowed"
REASON_STREAMING_REJECTED = "streaming not supported"
REASON_BUDGET_EXHAUSTED = "request budget exhausted"
REASON_UPSTREAM_UNAVAILABLE = "upstream unavailable"
REASON_UPSTREAM_REDIRECT_REJECTED = "upstream redirect rejected"
REASON_UPSTREAM_INVALID = "upstream invalid response"
REASON_UPSTREAM_TOO_LARGE = "upstream response too large"
REASON_DEADLINE_EXCEEDED = "deadline exceeded"

_STATUS_BY_REASON: dict[str, int] = {
    REASON_MALFORMED: 400,
    REASON_METHOD_NOT_ALLOWED: 405,
    REASON_PATH_NOT_ALLOWED: 404,
    REASON_HOST_NOT_ALLOWED: 400,
    REASON_TRANSFER_ENCODING_REJECTED: 400,
    REASON_INVALID_CONTENT_LENGTH: 400,
    REASON_TRAILING_BYTES: 400,
    REASON_BODY_TOO_LARGE: 413,
    REASON_HEAD_TOO_LARGE: 431,
    REASON_MEDIA_TYPE: 415,
    REASON_EXPECT_REJECTED: 400,
    REASON_CREDENTIALS_REJECTED: 400,
    REASON_INVALID_JSON: 400,
    REASON_MODEL_NOT_ALLOWED: 400,
    REASON_STREAMING_REJECTED: 400,
    REASON_BUDGET_EXHAUSTED: 503,
    REASON_UPSTREAM_UNAVAILABLE: 502,
    REASON_UPSTREAM_REDIRECT_REJECTED: 502,
    REASON_UPSTREAM_INVALID: 502,
    REASON_UPSTREAM_TOO_LARGE: 502,
    REASON_DEADLINE_EXCEEDED: 504,
}

_CREDENTIAL_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
})

_TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_REQUEST_LINE = re.compile(rb"^" + _TOKEN + rb" [\x21-\x7e]+ HTTP/1\.1$")
_HEADER_LINE = re.compile(rb"^" + _TOKEN + rb":[\x20-\x7e]*$")
_CONTENT_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}$")
_AUTHORITY_LABEL = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_AUTHORITY_FORBIDDEN = frozenset('@/\\?#"<>,;')
_MAX_AUTHORITY_LENGTH = 255
_MAX_HOST_LENGTH = 253
_USER_AGENT = "projectbrain-inference-broker"
_WRITE_PIECE_BYTES = 4096
_MAX_CONTENT_LENGTH_DIGITS = len(str(MAX_BODY_BYTES))


class _HeadTooLarge(Exception):
    """Raised when a request head exceeds the supported size."""


class _IncompleteRequest(Exception):
    """Raised when a request ends before the declared body arrives."""


class _DeadlineExceeded(Exception):
    """Raised when the request deadline passes before the request is read."""


def _split_authority(value: str) -> tuple[str | None, int | None]:
    """Split one authority into its host and its optional port.

    Returns `(None, None)` when the value is not a `host` or `host:port`
    shape. A bracketed host is unwrapped so an IPv6 literal keeps its
    brackets in the authority it came from.
    """
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None, None
        host = value[1:end]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None, None
        rest = value[end + 1 :]
        if not rest:
            return host, None
        if not rest.startswith(":"):
            return None, None
        port_text = rest[1:]
        if len(port_text) > 5 or not port_text.isdigit():
            return None, None
        return host, int(port_text)
    if value.count(":") > 1:
        return None, None
    if ":" in value:
        host, _, port_text = value.partition(":")
        if len(port_text) > 5 or not port_text.isdigit():
            return None, None
        return host, int(port_text)
    return value, None


def _host_is_safe(host: str) -> bool:
    """Report whether a host is an IP literal or a plain DNS name."""
    if not host or len(host) > _MAX_HOST_LENGTH:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return all(_AUTHORITY_LABEL.match(label) for label in host.split("."))


def _authority_is_safe(value: object) -> bool:
    """Report whether a fixed authority can be used as a `Host` value.

    The check fails closed on anything that could carry a second origin, a
    credential, or a control sequence into a `Host` header: userinfo, a
    scheme, a path, a query, a fragment, whitespace, control characters,
    and every character outside printable ASCII. The host itself must be an
    IP literal or a plain DNS name, and a port, when present, must be a real
    TCP port.
    """
    if not isinstance(value, str) or not value:
        return False
    if len(value) > _MAX_AUTHORITY_LENGTH or not value.isascii():
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        return False
    if any(char in _AUTHORITY_FORBIDDEN for char in value):
        return False
    host, port = _split_authority(value)
    if host is None:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    return _host_is_safe(host)


@dataclass(frozen=True)
class BrokerPolicy:
    """The pinned target and bounds of one broker.

    `upstream_host` must be an IP literal so that no name resolution can
    retarget the call, `upstream_path` must be an absolute path without a
    query, and `model` must be the exact model identifier the operator
    approved. The deadline and size bounds are capped so a policy cannot
    widen the supported limits.

    `client_authority` is the one `Host` authority the client may present.
    It is matched exactly and is never taken from the request beyond that
    comparison. `upstream_host_header` is the fixed `Host` value the broker
    sends upstream. An empty value means the pinned numeric authority, and
    every effective value is validated as a safe fixed authority, so
    neither can carry a second origin, a credential, or a control sequence
    into a header.
    """

    upstream_host: str
    upstream_port: int
    upstream_path: str
    model: str
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS
    max_body_bytes: int = MAX_BODY_BYTES
    max_response_bytes: int = MAX_RESPONSE_BYTES
    client_authority: str = ""
    upstream_host_header: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.upstream_host, str) or not self.upstream_host:
            raise ValueError("upstream_host must be an IP literal")
        try:
            ipaddress.ip_address(self.upstream_host)
        except ValueError as exc:
            raise ValueError("upstream_host must be an IP literal") from exc
        if (
            isinstance(self.upstream_port, bool)
            or not isinstance(self.upstream_port, int)
            or not 1 <= self.upstream_port <= 65535
        ):
            raise ValueError("upstream_port must be a TCP port")
        if (
            not isinstance(self.upstream_path, str)
            or not self.upstream_path.startswith("/")
            or any(
                char in " \t\r\n?#\\" or ord(char) < 32 or ord(char) > 126
                for char in self.upstream_path
            )
        ):
            raise ValueError("upstream_path must be an absolute path")
        if (
            not isinstance(self.model, str)
            or not self.model
            or len(self.model) > 200
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in self.model)
        ):
            raise ValueError("model must be a short identifier without whitespace")
        if (
            isinstance(self.deadline_seconds, bool)
            or not isinstance(self.deadline_seconds, (int, float))
            or not 0 < self.deadline_seconds <= MAX_DEADLINE_SECONDS
        ):
            raise ValueError("deadline_seconds is out of bounds")
        if (
            isinstance(self.max_body_bytes, bool)
            or not isinstance(self.max_body_bytes, int)
            or not 0 < self.max_body_bytes <= MAX_BODY_BYTES
        ):
            raise ValueError("max_body_bytes is out of bounds")
        if (
            isinstance(self.max_response_bytes, bool)
            or not isinstance(self.max_response_bytes, int)
            or not 0 < self.max_response_bytes <= MAX_RESPONSE_BYTES
        ):
            raise ValueError("max_response_bytes is out of bounds")
        client_authority = self.client_authority or self.authority
        if not _authority_is_safe(client_authority):
            raise ValueError("client_authority must be a safe fixed authority")
        upstream_host_header = self.upstream_host_header or self.authority
        if not _authority_is_safe(upstream_host_header):
            raise ValueError("upstream_host_header must be a safe fixed authority")
        object.__setattr__(self, "client_authority", client_authority)
        object.__setattr__(self, "upstream_host_header", upstream_host_header)

    @property
    def authority(self) -> str:
        """Return the pinned `host:port` authority of the connect address."""
        host = f"[{self.upstream_host}]" if ":" in self.upstream_host else self.upstream_host
        return f"{host}:{self.upstream_port}"


@dataclass(frozen=True)
class BrokerOutcome:
    """What the broker did with one request.

    `forwarded` is True only when the request reached the pinned upstream.
    `reason` is a fixed safe string and never contains request or response
    data.
    """

    status: int
    reason: str
    forwarded: bool
    upstream_status: int | None = None


@dataclass(frozen=True)
class _Head:
    """The parsed request line and headers of one request."""

    method: str
    target: str
    version: str
    headers: dict[str, list[str]]


def _crlf_only(head: bytes) -> bool:
    """Report whether every line break in the head is a CRLF pair."""
    for index, byte in enumerate(head):
        if byte == 0x0A and (index == 0 or head[index - 1] != 0x0D):
            return False
        if byte == 0x0D and head[index + 1 : index + 2] != b"\n":
            return False
    return True


def _parse_head(head: bytes) -> tuple[_Head | None, str]:
    """Parse a complete request head into a strict `_Head`.

    The head is fully buffered before parsing, so no incremental parser
    ambiguity is possible. Only CRLF line breaks, a single HTTP/1.1 request
    line, and plain `name: value` header lines are accepted; anything else
    fails closed.
    """
    if not head.endswith(b"\r\n\r\n"):
        return None, REASON_MALFORMED
    if not _crlf_only(head):
        return None, REASON_MALFORMED
    lines = head[:-4].split(b"\r\n")
    if not lines or not lines[0]:
        return None, REASON_MALFORMED
    if not _REQUEST_LINE.match(lines[0]):
        return None, REASON_MALFORMED
    method, target, version = (part.decode("ascii") for part in lines[0].split(b" "))
    header_lines = lines[1:]
    if len(header_lines) > MAX_HEADERS:
        return None, REASON_MALFORMED
    for line in header_lines:
        if not _HEADER_LINE.match(line):
            return None, REASON_MALFORMED
    block = b"\r\n".join(header_lines) + b"\r\n\r\n"
    message = email.parser.BytesParser(policy=email.policy.compat32).parsebytes(block)
    headers: dict[str, list[str]] = {}
    for name, value in message.items():
        headers.setdefault(name.lower(), []).append(value.strip())
    return _Head(method=method, target=target, version=version, headers=headers), ""


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject any duplicate object key so a model name cannot be ambiguous."""
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise ValueError("duplicate key")
        seen.add(key)
    return dict(pairs)


def _content_length(head: _Head) -> tuple[int | None, str]:
    """Return the single declared body length, or a failure reason."""
    lengths = head.headers.get("content-length", [])
    if len(lengths) != 1:
        return None, REASON_INVALID_CONTENT_LENGTH
    value = lengths[0]
    if (
        not value.isascii()
        or not value.isdigit()
        or len(value) > _MAX_CONTENT_LENGTH_DIGITS
    ):
        return None, REASON_INVALID_CONTENT_LENGTH
    try:
        length = int(value)
    except ValueError:
        return None, REASON_INVALID_CONTENT_LENGTH
    if length < 1 or value != str(length):
        return None, REASON_INVALID_CONTENT_LENGTH
    return length, ""


def _validate(policy: BrokerPolicy, head: _Head, body: bytes) -> str:
    """Check the request against the pinned policy.

    Returns an empty string when the request may be forwarded, otherwise a
    fixed reason. Nothing from the request is echoed into the reason.
    """
    if head.method != ALLOWED_METHOD:
        return REASON_METHOD_NOT_ALLOWED
    if head.target != policy.upstream_path:
        return REASON_PATH_NOT_ALLOWED
    if "transfer-encoding" in head.headers:
        return REASON_TRANSFER_ENCODING_REJECTED
    length, reason = _content_length(head)
    if reason:
        return reason
    assert length is not None
    if length > policy.max_body_bytes:
        return REASON_BODY_TOO_LARGE
    if length != len(body):
        return REASON_TRAILING_BYTES if len(body) > length else REASON_MALFORMED
    hosts = head.headers.get("host", [])
    if len(hosts) != 1 or hosts[0] != policy.client_authority:
        return REASON_HOST_NOT_ALLOWED
    if "expect" in head.headers:
        return REASON_EXPECT_REJECTED
    for name in _CREDENTIAL_HEADERS:
        if name in head.headers:
            return REASON_CREDENTIALS_REJECTED
    media_types = head.headers.get("content-type", [])
    if len(media_types) != 1:
        return REASON_MEDIA_TYPE
    if media_types[0].split(";")[0].strip().lower() != "application/json":
        return REASON_MEDIA_TYPE
    try:
        payload = json.loads(
            body.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys
        )
    except (UnicodeDecodeError, ValueError, RecursionError, MemoryError):
        # A deeply nested or oversized body can exhaust the parser stack or
        # the allocator. Both are refusals, never a way out of the broker.
        return REASON_INVALID_JSON
    if not isinstance(payload, dict):
        return REASON_INVALID_JSON
    if payload.get("model") != policy.model:
        return REASON_MODEL_NOT_ALLOWED
    if payload.get("stream"):
        return REASON_STREAMING_REJECTED
    return ""


def _error_payload(reason: str) -> bytes:
    """Return the fixed error body for a reason, without request data."""
    return json.dumps({"error": reason}, separators=(",", ":")).encode("ascii")


def _safe_content_type(value: str | None) -> str:
    """Return a safe media type for the client response."""
    if not value:
        return "application/json"
    media = value.split(";")[0].strip().lower()
    return media if _CONTENT_TYPE.match(media) else "application/json"


def _encode_response(
    status: int, payload: bytes, content_type: str = "application/json"
) -> bytes:
    """Frame one response with explicit length and no borrowed headers."""
    phrase = http.client.responses.get(status, "Response")
    head = (
        f"HTTP/1.1 {status} {phrase}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode("ascii")
    return head + payload


def _upstream_headers(policy: BrokerPolicy, body_length: int) -> dict[str, str]:
    """Return the only headers the broker is willing to send upstream.

    The `Host` value is the fixed authority of the policy. It is never
    copied from the client request and never carries the connect address
    unless the policy says so.
    """
    return {
        "Host": policy.upstream_host_header,
        "Content-Type": "application/json",
        "Content-Length": str(body_length),
        "Accept": "application/json",
        "User-Agent": _USER_AGENT,
        "Connection": "close",
    }


def _read_until_head(fd: int, limit: int, deadline: float) -> tuple[bytes, bytes]:
    """Read a request head from a pipe and return it with the remainder."""
    buffer = bytearray()
    while True:
        if len(buffer) > limit:
            raise _HeadTooLarge
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExceeded
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise _DeadlineExceeded
        chunk = os.read(fd, 65536)
        if not chunk:
            raise _IncompleteRequest
        buffer.extend(chunk)
        index = buffer.find(b"\r\n\r\n")
        if index != -1:
            head = bytes(buffer[: index + 4])
            if len(head) > limit:
                raise _HeadTooLarge
            return head, bytes(buffer[index + 4 :])


def _read_exactly(fd: int, count: int, deadline: float) -> bytes:
    """Read exactly `count` bytes from a pipe or fail closed."""
    chunks: list[bytes] = []
    remaining_bytes = count
    while remaining_bytes > 0:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineExceeded
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise _DeadlineExceeded
        chunk = os.read(fd, remaining_bytes)
        if not chunk:
            raise _IncompleteRequest
        chunks.append(chunk)
        remaining_bytes -= len(chunk)
    return b"".join(chunks)


def _has_pending(fd: int) -> bool:
    """Report whether extra bytes are waiting after the request body.

    A closed pipe also reads as ready, so the check reads a byte and treats
    end of file as no pending data. A byte that is already waiting means the
    peer pipelined a second request, which the broker refuses.
    """
    try:
        ready, _, _ = select.select([fd], [], [], 0)
    except (OSError, ValueError):
        return False
    if not ready:
        return False
    try:
        chunk = os.read(fd, 1)
    except OSError:
        return False
    return bool(chunk)


class Broker:
    """A one-shot broker in front of one pinned inference endpoint.

    The broker accepts one request, forwards at most one request upstream,
    and refuses everything else. The upstream request is built by the broker
    itself, so no client header, credential, or framing hint is forwarded.
    The single upstream slot is reserved before the request is forwarded and
    is never refunded, so a failed upstream call still ends the broker.
    """

    def __init__(self, policy: BrokerPolicy) -> None:
        self._policy = policy
        self._lock = threading.Lock()
        self._reserved = False
        self._upstream_attempts = 0

    @property
    def policy(self) -> BrokerPolicy:
        """Return the pinned policy of this broker."""
        return self._policy

    @property
    def upstream_attempts(self) -> int:
        """Return how many upstream attempts this broker reserved."""
        with self._lock:
            return self._upstream_attempts

    def handle(self, raw_request: bytes) -> bytes:
        """Answer one complete raw HTTP request with one raw HTTP response."""
        deadline = time.monotonic() + self._policy.deadline_seconds
        index = raw_request.find(b"\r\n\r\n")
        if index == -1:
            return self._reject(REASON_MALFORMED)
        head_bytes = raw_request[: index + 4]
        body = raw_request[index + 4 :]
        if len(head_bytes) > MAX_HEAD_BYTES:
            return self._reject(REASON_HEAD_TOO_LARGE)
        head, reason = _parse_head(head_bytes)
        if head is None:
            return self._reject(reason)
        status, reason, payload, content_type = self._process(head, body, deadline)
        return _encode_response(status, payload, content_type)

    def serve(self, reader_fd: int, writer_fd: int) -> BrokerOutcome:
        """Serve one request read from a pipe and write one response to a pipe.

        The response is written to `writer_fd`. Both descriptors are closed
        when the call ends, including when an unexpected error ends it, so
        a refused or failed request cannot leave a descriptor behind on the
        peer. Bytes that arrive after the declared body are refused when
        they are already waiting and are never forwarded.
        """
        try:
            return self._serve(reader_fd, writer_fd)
        finally:
            _close_fd(reader_fd)
            _close_fd(writer_fd)

    def _serve(self, reader_fd: int, writer_fd: int) -> BrokerOutcome:
        """Serve one request and answer it on the writer descriptor."""
        deadline = time.monotonic() + self._policy.deadline_seconds
        try:
            head_bytes, remainder = _read_until_head(reader_fd, MAX_HEAD_BYTES, deadline)
        except _HeadTooLarge:
            return self._write(writer_fd, REASON_HEAD_TOO_LARGE, deadline)
        except _DeadlineExceeded:
            return self._write(writer_fd, REASON_DEADLINE_EXCEEDED, deadline)
        except _IncompleteRequest:
            return self._write(writer_fd, REASON_MALFORMED, deadline)
        head, reason = _parse_head(head_bytes)
        if head is None:
            return self._write(writer_fd, reason, deadline)
        length, reason = _content_length(head)
        if reason:
            return self._write(writer_fd, reason, deadline)
        assert length is not None
        if length > self._policy.max_body_bytes:
            return self._write(writer_fd, REASON_BODY_TOO_LARGE, deadline)
        if len(remainder) > length:
            return self._write(writer_fd, REASON_TRAILING_BYTES, deadline)
        try:
            body = remainder + _read_exactly(reader_fd, length - len(remainder), deadline)
        except _DeadlineExceeded:
            return self._write(writer_fd, REASON_DEADLINE_EXCEEDED, deadline)
        except _IncompleteRequest:
            return self._write(writer_fd, REASON_MALFORMED, deadline)
        if _has_pending(reader_fd):
            return self._write(writer_fd, REASON_TRAILING_BYTES, deadline)
        status, reason, payload, content_type = self._process(head, body, deadline)
        return self._write_response(
            writer_fd, status, reason, payload, content_type, deadline
        )

    def _reject(self, reason: str) -> bytes:
        """Return the fixed error response for a reason."""
        status = _STATUS_BY_REASON[reason]
        return _encode_response(status, _error_payload(reason))

    def _process(
        self, head: _Head, body: bytes, deadline: float
    ) -> tuple[int, str, bytes, str]:
        """Validate, reserve, and forward one request."""
        reason = _validate(self._policy, head, body)
        if reason:
            status = _STATUS_BY_REASON[reason]
            return status, reason, _error_payload(reason), "application/json"
        if not self._reserve():
            status = _STATUS_BY_REASON[REASON_BUDGET_EXHAUSTED]
            return (
                status,
                REASON_BUDGET_EXHAUSTED,
                _error_payload(REASON_BUDGET_EXHAUSTED),
                "application/json",
            )
        return self._forward(body, deadline)

    def _reserve(self) -> bool:
        """Reserve the single upstream request slot atomically."""
        with self._lock:
            if self._reserved:
                return False
            self._reserved = True
            self._upstream_attempts += 1
            return True

    def _forward(self, body: bytes, deadline: float) -> tuple[int, str, bytes, str]:
        """Forward the pinned request upstream and frame the result."""
        policy = self._policy
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return self._failure(REASON_DEADLINE_EXCEEDED)
        connection = http.client.HTTPConnection(
            policy.upstream_host, policy.upstream_port, timeout=remaining
        )
        try:
            connection.request(
                ALLOWED_METHOD,
                policy.upstream_path,
                body=body,
                headers=_upstream_headers(policy, len(body)),
            )
            response = connection.getresponse()
            status = response.status
            if 300 <= status < 400:
                return self._failure(REASON_UPSTREAM_REDIRECT_REJECTED)
            if status < 200:
                return self._failure(REASON_UPSTREAM_INVALID)
            encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
            if encoding not in ("", "identity"):
                return self._failure(REASON_UPSTREAM_INVALID)
            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self._failure(REASON_DEADLINE_EXCEEDED)
                if connection.sock is not None:
                    connection.sock.settimeout(remaining)
                chunk = response.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > policy.max_response_bytes:
                    return self._failure(REASON_UPSTREAM_TOO_LARGE)
                chunks.append(chunk)
            if response.length is not None and response.length > 0:
                return self._failure(REASON_UPSTREAM_INVALID)
            content_type = _safe_content_type(response.getheader("Content-Type"))
            return status, "ok", b"".join(chunks), content_type
        except TimeoutError:
            return self._failure(REASON_DEADLINE_EXCEEDED)
        except http.client.IncompleteRead:
            return self._failure(REASON_UPSTREAM_INVALID)
        except (OSError, http.client.HTTPException):
            return self._failure(REASON_UPSTREAM_UNAVAILABLE)
        finally:
            connection.close()

    def _failure(self, reason: str) -> tuple[int, str, bytes, str]:
        """Return the fixed failure tuple for a reason."""
        status = _STATUS_BY_REASON[reason]
        return status, reason, _error_payload(reason), "application/json"

    def _write(self, writer_fd: int, reason: str, deadline: float) -> BrokerOutcome:
        """Write the fixed error response for a reason."""
        status = _STATUS_BY_REASON[reason]
        payload = _error_payload(reason)
        written = _write_all(writer_fd, _encode_response(status, payload), deadline)
        if not written:
            return BrokerOutcome(
                status=_STATUS_BY_REASON[REASON_DEADLINE_EXCEEDED],
                reason=REASON_DEADLINE_EXCEEDED,
                forwarded=False,
            )
        return BrokerOutcome(status=status, reason=reason, forwarded=False)

    def _write_response(
        self,
        writer_fd: int,
        status: int,
        reason: str,
        payload: bytes,
        content_type: str,
        deadline: float,
    ) -> BrokerOutcome:
        """Write one response."""
        written = _write_all(
            writer_fd, _encode_response(status, payload, content_type), deadline
        )
        if not written:
            return BrokerOutcome(
                status=_STATUS_BY_REASON[REASON_DEADLINE_EXCEEDED],
                reason=REASON_DEADLINE_EXCEEDED,
                forwarded=False,
            )
        return BrokerOutcome(
            status=status,
            reason=reason,
            forwarded=reason == "ok",
            upstream_status=status if reason == "ok" else None,
        )


def _close_fd(fd: int) -> None:
    """Close one descriptor without raising."""
    try:
        os.close(fd)
    except OSError:
        pass


def _write_all(fd: int, payload: bytes, deadline: float) -> bool:
    """Write every byte of a payload before the deadline.

    The payload is written in pipe-sized pieces so a full pipe cannot block
    the write past the deadline. Returns False when the deadline passes
    before the payload is written; a partial response then reaches the peer,
    which its own length check detects.
    """
    written = 0
    while written < len(payload):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            _, ready, _ = select.select([], [fd], [], remaining)
        except (OSError, ValueError):
            return False
        if not ready:
            return False
        try:
            written += os.write(fd, payload[written : written + _WRITE_PIECE_BYTES])
        except OSError:
            return False
    return True

"""Token validation for the fictional Ledger API token checker.

A request arrives with a bearer token. This module delegates a remote-validation
POST request to an injected transport and returns its verdict. The default
transport raises instead of performing network I/O. Delegation alone does not
prove that a real HTTP request occurred.
"""

from __future__ import annotations

from typing import Protocol

TOKEN_VALIDATION_ENDPOINT = "https://token-service.invalid/v1/validate"


class Transport(Protocol):
    def post(self, endpoint: str, payload: dict[str, str]) -> dict[str, str]: ...


class UnconfiguredTransport:
    def post(self, endpoint: str, payload: dict[str, str]) -> dict[str, str]:
        raise RuntimeError("No HTTP transport configured; network is disabled by default.")


class TokenService:
    """Delegate token validity to the transport, not a local token store."""

    def __init__(self, transport: Transport | None = None) -> None:
        self.transport = transport if transport is not None else UnconfiguredTransport()

    def validate(self, token: str) -> str:
        """Request a verdict through the injected transport."""
        response = self.transport.post(TOKEN_VALIDATION_ENDPOINT, {"token": token})
        return response["verdict"]


def validate_token(token: str, service: TokenService | None = None) -> str:
    """Return the verdict supplied through the service's transport.

    The result is one of "valid", "invalid", "expired", or "revoked".
    """
    client = service if service is not None else TokenService()
    return client.validate(token)

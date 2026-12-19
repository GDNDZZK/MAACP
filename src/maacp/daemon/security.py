# SPDX-License-Identifier: AGPL-3.0-only
"""Daemon HTTP security: token lifecycle and Host/Origin/Bearer ASGI middleware.

Implements ARCHITECTURE.md §2.3 and §2.10:
- Random 32-byte hex Bearer token stored atomically in `Paths.token_file` with
  POSIX `0o600` permissions.
- Constant-time `Authorization: Bearer <token>` validation on `/mcp` and
  `/control/*` (401 `AUTH_FAILED` on missing or invalid token).
- Strict `Host` whitelist (`127.0.0.1:<port>`, `localhost:<port>`,
  `[::1]:<port>`, plus configured `daemon.allowed_hosts` when `--allow-remote`)
  returning 403 to prevent DNS rebinding.
- Strict `Origin` validation (absent/empty allowed for non-browser clients;
  non-empty must match allowed host whitelist) returning 403 to prevent CSRF.
- Rejects `/mcp` calls with 503 `DAEMON_SHUTTING_DOWN` once shutdown begins.
"""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from maacp.errors import ErrorCode, MaacpError
from maacp.util.atomic import atomic_write_text

TOKEN_NUM_BYTES: int = 32
TOKEN_FILE_MODE: int = 0o600


def generate_token(num_bytes: int = TOKEN_NUM_BYTES) -> str:
    """Generate a cryptographically random hex token (default 32 bytes -> 64 hex chars)."""
    return secrets.token_hex(num_bytes)


def write_token_file(path: Path, token: str) -> Path:
    """Atomically write the Bearer token to `path` with POSIX `0o600` permissions."""
    return atomic_write_text(path, f"{token}\n", mode=TOKEN_FILE_MODE)


def read_token_file(path: Path) -> str | None:
    """Read and strip a Bearer token from `path`, returning `None` if absent/unreadable."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def is_loopback_host(host: str) -> bool:
    """Return True if `host` refers to a loopback address (`127.0.0.1`, `localhost`, `::1`)."""
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def format_host_port(host: str, port: int) -> str:
    """Format `host:port` bracketing raw IPv6 literals."""
    cleaned = host.strip().lower()
    if ":" in cleaned and not (cleaned.startswith("[") and cleaned.endswith("]")):
        return f"[{cleaned}]:{port}"
    return f"{cleaned}:{port}"


def _host_has_explicit_port(host_entry: str) -> bool:
    """Detect whether a normalized host entry already specifies a `:port` suffix."""
    if host_entry.startswith("["):
        return "]:" in host_entry
    # Bare IPv6 address has multiple colons and no brackets.
    if host_entry.count(":") > 1:
        return False
    if ":" in host_entry:
        _, maybe_port = host_entry.rsplit(":", 1)
        return maybe_port.isdigit()
    return False


@dataclass
class SecurityConfig:
    """Mutable runtime security policy evaluated by `DaemonSecurityMiddleware`."""

    token: str
    bind_host: str = "127.0.0.1"
    port: int = 52790
    allow_remote: bool = False
    allowed_hosts: list[str] = field(default_factory=list)
    public_paths: frozenset[str] = frozenset()
    shutting_down_fn: Callable[[], bool] | None = None

    def compute_allowed_hosts(self) -> set[str]:
        """Compute the lowercase set of permitted HTTP `Host` header values."""
        port = int(self.port)
        allowed: set[str] = {
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
        }
        if port in (80, 443):
            allowed.update({"127.0.0.1", "localhost", "[::1]"})

        if self.allow_remote:
            bind_clean = self.bind_host.strip().lower()
            if bind_clean and bind_clean not in {"0.0.0.0", "::", "[::]", "*"}:
                allowed.add(format_host_port(bind_clean, port))
                if port in (80, 443):
                    allowed.add(
                        f"[{bind_clean}]"
                        if ":" in bind_clean and not bind_clean.startswith("[")
                        else bind_clean
                    )

            for raw_entry in self.allowed_hosts:
                entry = raw_entry.strip().lower()
                if not entry:
                    continue
                if _host_has_explicit_port(entry):
                    allowed.add(entry)
                else:
                    allowed.add(format_host_port(entry, port))
                    if port in (80, 443):
                        allowed.add(
                            f"[{entry}]"
                            if ":" in entry and not entry.startswith("[")
                            else entry
                        )

        return allowed

    def is_host_allowed(self, host_header: str | None) -> bool:
        """Validate the HTTP `Host` header against the whitelist."""
        if not host_header:
            return False
        normalized = host_header.strip().lower()
        return normalized in self.compute_allowed_hosts()

    def is_origin_allowed(self, origin_header: str | None) -> bool:
        """Validate HTTP `Origin` (empty/absent allowed; non-empty must be whitelisted)."""
        if origin_header is None or not origin_header.strip():
            return True
        raw = origin_header.strip()
        if raw.lower() == "null":
            return False
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https"}:
            return False
        if not parsed.netloc or parsed.username or parsed.password:
            return False
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            return False
        return parsed.netloc.lower() in self.compute_allowed_hosts()

    def is_token_valid(self, auth_header: str | None) -> bool:
        """Validate `Authorization: Bearer <token>` using constant-time comparison."""
        if not auth_header:
            return False
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        provided = parts[1].strip()
        if not provided or not self.token:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), self.token.encode("utf-8"))


def _extract_headers(scope: Scope) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_name, raw_val in scope.get("headers", ()):
        name = raw_name.decode("latin-1").lower()
        # Preserve first header value if duplicated; reject spoofed duplicate Host/Origin separately
        if name not in headers:
            headers[name] = raw_val.decode("latin-1")
    return headers


def _has_duplicate_header(scope: Scope, target: str) -> bool:
    count = 0
    for raw_name, _ in scope.get("headers", ()):
        if raw_name.decode("latin-1").lower() == target:
            count += 1
            if count > 1:
                return True
    return False


class DaemonSecurityMiddleware:
    """Pure ASGI security middleware protecting `/mcp` and `/control/*`.

    Uses pure ASGI (not Starlette `BaseHTTPMiddleware`) so Streamable HTTP / SSE
    streaming responses pass through untouched without buffering or deadlocks.
    """

    def __init__(self, app: ASGIApp, config: SecurityConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "")
        headers = _extract_headers(scope)

        # 1. Host header validation (DNS rebinding protection) -> 403
        host_header = headers.get("host")
        if _has_duplicate_header(scope, "host") or not self.config.is_host_allowed(host_header):
            err = MaacpError(
                ErrorCode.AUTH_FAILED,
                "Forbidden Host header",
                details={"host": host_header},
            )
            response = JSONResponse(err.to_envelope(), status_code=403)
            await response(scope, receive, send)
            return

        # 2. Origin header validation (CSRF / browser rebinding protection) -> 403
        origin_header = headers.get("origin")
        if _has_duplicate_header(scope, "origin") or not self.config.is_origin_allowed(
            origin_header
        ):
            err = MaacpError(
                ErrorCode.AUTH_FAILED,
                "Forbidden Origin header",
                details={"origin": origin_header},
            )
            response = JSONResponse(err.to_envelope(), status_code=403)
            await response(scope, receive, send)
            return

        # 3. Bearer token authentication -> 401
        if path not in self.config.public_paths:
            auth_header = headers.get("authorization")
            if not self.config.is_token_valid(auth_header):
                err = MaacpError(
                    ErrorCode.AUTH_FAILED,
                    "Missing or invalid Authorization Bearer token",
                )
                response = JSONResponse(
                    err.to_envelope(),
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

        # 4. Reject new MCP requests once daemon enters graceful shutdown -> 503
        if (
            path.startswith("/mcp")
            and self.config.shutting_down_fn is not None
            and self.config.shutting_down_fn()
        ):
            err = MaacpError(
                ErrorCode.DAEMON_SHUTTING_DOWN,
                "MAACP daemon is shutting down and cannot accept new MCP requests",
            )
            response = JSONResponse(err.to_envelope(), status_code=503)
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def build_security_headers(token: str) -> dict[str, Any]:
    """Return standard Authorization header dict for internal HTTP clients."""
    return {"Authorization": f"Bearer {token}"}


__all__ = [
    "TOKEN_FILE_MODE",
    "TOKEN_NUM_BYTES",
    "DaemonSecurityMiddleware",
    "SecurityConfig",
    "build_security_headers",
    "format_host_port",
    "generate_token",
    "is_loopback_host",
    "read_token_file",
    "write_token_file",
]

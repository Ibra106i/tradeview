"""Runtime configuration for ``tradeview-mcp``.

Environment is the source of truth; CLI flags override it. Secrets are never
stored here: the optional bearer token is read from the environment (or a file
path) only when HTTP transport is used.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_MAX_NOTIONAL = 25_000.0
DEFAULT_MAX_ROWS = 5_000
DEFAULT_MAX_BYTES = 262_144
# The API is local and trusted; its payloads may be far larger than the response
# budget we hand a client (5,000 daily bars is ~1.5 MB of JSON). ``max_bytes``
# limits what a tool returns, not what it is allowed to read.
DEFAULT_MAX_UPSTREAM_BYTES = 32 * 1024 * 1024
DEFAULT_RPS = 5.0
DEFAULT_AUDIT_PATH = "data/mcp-audit.jsonl"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(slots=True)
class McpConfig:
    base_url: str = DEFAULT_BASE_URL
    allow_writes: bool = False
    max_notional: float = DEFAULT_MAX_NOTIONAL
    max_rows: int = DEFAULT_MAX_ROWS
    max_bytes: int = DEFAULT_MAX_BYTES
    max_upstream_bytes: int = DEFAULT_MAX_UPSTREAM_BYTES
    rps: float = DEFAULT_RPS
    audit_path: Path = field(default_factory=lambda: Path(DEFAULT_AUDIT_PATH))
    token: str | None = None
    # Credential the adapter sends to the Terminal API. Needed when the adapter
    # is mounted inside an authenticated terminal: its HTTP calls cross the same
    # auth gate as any other client.
    upstream_token: str | None = None
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8765
    timeout_seconds: float = 20.0
    verbose: bool = False

    @classmethod
    def from_env(cls) -> "McpConfig":
        base = Path(os.environ.get("TRADEVIEW_MCP_AUDIT", DEFAULT_AUDIT_PATH))
        return cls(
            base_url=os.environ.get("TRADEVIEW_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            allow_writes=_env_bool("TRADEVIEW_MCP_ALLOW_WRITES", False),
            max_notional=_env_float("TRADEVIEW_MCP_MAX_NOTIONAL", DEFAULT_MAX_NOTIONAL),
            max_rows=_env_int("TRADEVIEW_MCP_MAX_ROWS", DEFAULT_MAX_ROWS),
            max_bytes=_env_int("TRADEVIEW_MCP_MAX_BYTES", DEFAULT_MAX_BYTES),
            max_upstream_bytes=_env_int(
                "TRADEVIEW_MCP_MAX_UPSTREAM_BYTES", DEFAULT_MAX_UPSTREAM_BYTES
            ),
            rps=max(0.1, _env_float("TRADEVIEW_MCP_RPS", DEFAULT_RPS)),
            audit_path=base,
            token=os.environ.get("TRADEVIEW_MCP_TOKEN") or None,
            upstream_token=os.environ.get("TRADEVIEW_MCP_UPSTREAM_TOKEN") or None,
            timeout_seconds=max(
                1.0, _env_float("TRADEVIEW_MCP_TIMEOUT", 20.0)
            ),
        )

    def clamped_rows(self, requested: int | None, default: int = 300) -> int:
        value = default if requested is None else int(requested)
        return max(1, min(value, self.max_rows))

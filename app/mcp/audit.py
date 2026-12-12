"""Append-only audit trail for MCP writes.

Arguments are hashed rather than stored: the trail proves *that* a write happened
and what tool was used without copying account data or symbols into a second
file. Result status is logged separately.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class AuditLog:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def write(self, tool: str, arguments: dict[str, Any], *, status: str, detail: str | None = None) -> None:
        payload = {
            "at": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "args_sha256": _hash(arguments),
            "status": status,
        }
        if detail:
            payload["detail"] = detail[:300]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, separators=(",", ":")) + "\n")


def _hash(arguments: dict[str, Any]) -> str:
    raw = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = ["AuditLog"]

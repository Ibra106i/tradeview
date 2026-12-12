"""Shared response models and tool failures."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict


class ToolResult(BaseModel):
    """Published outputSchema for every tool.

    Individual tools add fields freely (``additionalProperties: true``), while the
    common success/error pair makes failures machine-readable for clients that
    only inspect structuredContent.
    """

    model_config = ConfigDict(extra="allow")

    success: bool = True
    error: str | None = None


class ToolFailure(Exception):
    """A deliberate, user-facing tool failure."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hint: str | None = None,
        details: Any = None,
    ):
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.details = details

    def text(self) -> str:
        suffix = f"\n\nHint: {self.hint}" if self.hint else ""
        return f"{self.code}: {self}\n{suffix}"


@dataclass(slots=True)
class Outcome:
    """What a tool body returns; the registry turns it into CallToolResult."""

    structured: dict[str, Any]
    markdown: str
    is_error: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


__all__ = ["Outcome", "ToolFailure", "ToolResult"]

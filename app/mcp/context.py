"""Shared dependencies for tool bodies."""

from __future__ import annotations

from typing import Any

from app.mcp.audit import AuditLog
from app.mcp.client import TerminalClient
from app.mcp.config import McpConfig
from app.mcp.symbols import ResolvedSymbol, SymbolResolver
from app.services.directory import Directory


class ToolContext:
    def __init__(
        self,
        config: McpConfig,
        client: TerminalClient,
        *,
        directory: Directory | None = None,
    ):
        self.config = config
        self.client = client
        self._directory = directory
        self.resolver = SymbolResolver(directory)
        self.audit = AuditLog(config.audit_path)

    @property
    def directory(self) -> Directory:
        if self._directory is None:
            self._directory = Directory()
            self.resolver = SymbolResolver(self._directory)
        return self._directory

    def resolve(self, symbol: str) -> ResolvedSymbol:
        return self.resolver.resolve(symbol)

    async def quote(self, symbol: str) -> dict[str, Any]:
        return await self.client.get("/quote", symbol=symbol)

    async def quotes(self, symbols: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        if not symbols:
            return {}, {}
        payload = await self.client.get("/quotes", symbols=",".join(symbols))
        quotes = payload.get("quotes") or {}
        errors = payload.get("errors") or {}
        return quotes, errors

    def audit_write(self, tool: str, arguments: dict[str, Any], *, status: str, detail: str | None = None) -> None:
        if self.config.allow_writes:
            self.audit.write(tool, arguments, status=status, detail=detail)


__all__ = ["ToolContext"]

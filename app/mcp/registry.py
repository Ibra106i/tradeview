"""Tool registration: schema, error envelopes, markdown and write gating."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Annotated, Any, Callable

from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import create_model

from app.mcp.client import TerminalError
from app.mcp.context import ToolContext
from app.mcp.format import guide_markdown, json_size, truncate_markdown
from app.mcp.schemas import Outcome, ToolFailure, ToolResult


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    destructive: bool
    write: bool


class ToolRegistry:
    def __init__(self, server: Any, context: ToolContext):
        self.server = server
        self.context = context
        self.specs: list[ToolSpec] = []
        self.names: set[str] = set()
        self.write_names: set[str] = set()

    def add(
        self,
        handler: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        read_only: bool = True,
        destructive: bool = False,
        idempotent: bool = True,
        write: bool = False,
    ) -> None:
        tool_name = name or handler.__name__
        if tool_name in self.names:
            raise ValueError(f"duplicate MCP tool {tool_name!r}")
        if write:
            # Remember the name even when the tool stays unregistered, so a call
            # gets ``write_disabled`` instead of a bare "unknown tool".
            self.write_names.add(tool_name)
            if not self.context.config.allow_writes:
                return

        description = description or inspect.getdoc(handler) or tool_name
        try:
            signature = inspect.signature(handler, eval_str=True)
        except Exception:  # pragma: no cover - only unusual annotations
            signature = inspect.signature(handler)
        schema = _schema_for(tool_name, signature)

        async def wrapper(**kwargs: Any) -> Annotated[CallToolResult, ToolResult]:
            if write:
                self.context.audit_write(tool_name, kwargs, status="attempt")
            try:
                result = await handler(**kwargs)
            except ToolFailure as exc:
                if write:
                    self.context.audit_write(
                        tool_name, kwargs, status="error", detail=f"{exc.code}: {exc}"
                    )
                return failure_result(exc.code, str(exc), hint=exc.hint, details=exc.details)
            except TerminalError as exc:
                if write:
                    self.context.audit_write(
                        tool_name, kwargs, status="error", detail=f"{exc.code}: {exc}"
                    )
                return failure_result(exc.code, str(exc), details=exc.details)
            except (ValueError, TypeError, KeyError) as exc:
                if write:
                    self.context.audit_write(
                        tool_name, kwargs, status="error", detail=f"invalid_argument: {exc}"
                    )
                return failure_result(
                    "invalid_argument",
                    str(exc) or type(exc).__name__,
                    hint="Check the argument names and types against this tool's guide.",
                )
            if write:
                self.context.audit_write(
                    tool_name,
                    kwargs,
                    status="error" if result.is_error else "ok",
                    detail=result.structured.get("error"),
                )
            return _success(result, self.context.config.max_bytes)

        wrapper.__name__ = tool_name
        wrapper.__qualname__ = tool_name
        wrapper.__doc__ = description
        wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
            return_annotation=Annotated[CallToolResult, ToolResult]
        )
        self.server.add_tool(
            wrapper,
            name=tool_name,
            description=description,
            annotations=ToolAnnotations(
                title=tool_name,
                read_only_hint=read_only,
                destructive_hint=destructive,
                idempotent_hint=idempotent,
                open_world_hint=False,
            ),
            structured_output=True,
        )
        self.specs.append(
            ToolSpec(
                name=tool_name,
                description=description,
                input_schema=schema,
                read_only=read_only,
                destructive=destructive,
                write=write,
            )
        )
        self.names.add(tool_name)

    def add_guides(self) -> None:
        for spec in self.specs:
            text = guide_markdown(
                spec.name,
                spec.description,
                spec.input_schema,
                read_only=spec.read_only,
                destructive=spec.destructive,
            )
            guide = _constant_prompt(text)
            guide.__name__ = f"{spec.name}_guide"
            guide.__doc__ = f"How to call {spec.name}."
            self.server.prompt(
                name=f"{spec.name}_guide",
                title=f"{spec.name} usage guide",
                description=f"How to call {spec.name}.",
            )(guide)

    def add_prompt(self, name: str, text: str, description: str) -> None:
        prompt = _constant_prompt(text)
        prompt.__name__ = name
        prompt.__doc__ = description
        self.server.prompt(name=name, description=description)(prompt)


def _constant_prompt(text: str):
    """A zero-argument prompt body. The SDK rejects ``_``-prefixed parameters."""

    def prompt() -> str:
        return text

    return prompt


def _schema_for(name: str, signature: inspect.Signature) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for parameter in signature.parameters.values():
        if parameter.kind in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD):
            continue
        annotation = (
            parameter.annotation
            if parameter.annotation is not inspect.Parameter.empty
            else Any
        )
        default = (
            parameter.default
            if parameter.default is not inspect.Parameter.empty
            else ...
        )
        fields[parameter.name] = (annotation, default)
    model = create_model(f"{name}Arguments", **fields)
    return model.model_json_schema()


def _success(outcome: Outcome, budget: int | None = None) -> CallToolResult:
    text, _truncated = truncate_markdown(outcome.markdown)
    structured = {"success": True, **outcome.structured}
    if budget is not None and json_size(structured) > budget:
        # Tools that can trim (get_ohlcv) do so before this point. Anything else
        # would hand the client a payload over its own budget, so say so and let
        # it ask for less rather than silently dropping data.
        return failure_result(
            "response_too_large",
            f"result is {json_size(structured)} bytes; the cap is {budget}",
            hint=(
                "Lower the row or limit argument (for example `limit`, `count` or "
                "`days`). Structured data is never silently cut."
            ),
        )
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=outcome.is_error,
    )


def failure_result(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    details: Any = None,
) -> CallToolResult:
    """Build the documented error envelope for any tool-layer failure."""
    error = f"{code}: {message}"
    structured: dict[str, Any] = {"success": False, "error": error}
    if hint:
        structured["hint"] = hint
    if details:
        structured["details"] = details
    text = error + (f"\n\nHint: {hint}" if hint else "")
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=structured,
        is_error=True,
    )


__all__ = ["ToolRegistry", "ToolSpec", "failure_result"]

"""TradingView-compatible MCP server for this terminal.

The package is intentionally a thin adapter: all data comes from the Terminal
HTTP API, and derived maths (aggregation, indicators, screener filtering) lives
here so the API stays a pure data plane.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"

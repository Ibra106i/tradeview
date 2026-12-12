"""Entry point for the Tradeview MCP adapter.

    python -m scripts.tradeview_mcp
    python -m scripts.tradeview_mcp --transport http --port 8765

Equivalent to the ``tradeview-mcp`` console script installed with the ``mcp``
extra. See ``docs/mcp-server-plan.md`` for configuration and safety limits.
"""

from __future__ import annotations

import sys

from app.mcp.server import main

if __name__ == "__main__":
    main(sys.argv[1:])

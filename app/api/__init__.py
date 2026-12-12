"""HTTP routes."""

from app.api import (
    routes_alerts,
    routes_health,
    routes_history,
    routes_quote,
    routes_watchlist,
)

__all__ = [
    "routes_alerts",
    "routes_health",
    "routes_history",
    "routes_quote",
    "routes_watchlist",
]

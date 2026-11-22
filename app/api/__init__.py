"""HTTP routes."""

from app.api import routes_health, routes_history, routes_quote, routes_watchlist

__all__ = ["routes_health", "routes_history", "routes_quote", "routes_watchlist"]

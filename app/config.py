"""Settings loaded from environment / .env.

Secrets are never hardcoded: everything comes from the process environment or a
gitignored ``.env`` file at the project root.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]

CAPABILITIES: tuple[str, ...] = ("candles", "quote", "corporate_actions")


class Settings(BaseSettings):
    """Runtime configuration. Env var names are the field names upper-cased."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        # Let callers (and tests) use the field name as well as the env alias.
        populate_by_name=True,
    )

    data_dir: Path = Field(default=PROJECT_ROOT / "data")

    # Fallback chains (ordered, comma separated). First element is the primary.
    provider_chain: str = "yfinance,alpaca"
    provider_chain_candles: str | None = None
    provider_chain_quote: str | None = None
    provider_chain_actions: str | None = None

    # Circuit breaker
    breaker_failure_threshold: int = 3
    breaker_cooldown_seconds: float = 60.0

    # Alpaca (optional; provider disables itself when unset)
    alpaca_key_id: str | None = None
    alpaca_secret: str | None = None
    alpaca_feed: str = "iex"
    alpaca_rate_limit_per_minute: int = 200

    http_timeout_seconds: float = 20.0

    # Single-user access control. Empty means "open", which is only allowed on
    # loopback; a public bind without a token refuses to start. The prefixed
    # name is the documented one; the bare alias keeps older setups working and
    # matches the rest of this file's fields.
    access_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("TRADEVIEW_ACCESS_TOKEN", "ACCESS_TOKEN"),
    )
    session_secret: str | None = Field(
        default=None,
        validation_alias=AliasChoices("TRADEVIEW_SESSION_SECRET", "SESSION_SECRET"),
    )
    session_ttl_hours: int = Field(
        default=24 * 14,
        validation_alias=AliasChoices("TRADEVIEW_SESSION_TTL_HOURS", "SESSION_TTL_HOURS"),
    )
    # Cookies need TLS; plain-HTTP local development turns this off explicitly.
    cookie_secure: bool = Field(
        default=True,
        validation_alias=AliasChoices("TRADEVIEW_COOKIE_SECURE", "COOKIE_SECURE"),
    )
    # Expose the MCP adapter at /mcp from the same process and port.
    mcp_mount: bool = Field(
        default=True,
        validation_alias=AliasChoices("TRADEVIEW_MCP_MOUNT", "MCP_MOUNT"),
    )
    mcp_token: str | None = Field(
        default=None,
        validation_alias=AliasChoices("TRADEVIEW_MCP_TOKEN", "MCP_TOKEN"),
    )
    mcp_allow_writes: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRADEVIEW_MCP_ALLOW_WRITES", "MCP_ALLOW_WRITES"),
    )
    # Hostname(s) the MCP transport answers for, comma separated. The MCP SDK
    # rejects unknown Host headers (DNS-rebinding protection), so a deployed app
    # must name its public host. FLY_APP_NAME is used automatically when set.
    public_host: str | None = Field(
        default=None,
        validation_alias=AliasChoices("TRADEVIEW_PUBLIC_HOST", "PUBLIC_HOST"),
    )
    # Which profile a bearer token acts as (MCP, curl, scripts).
    api_profile: str = Field(
        default="ibrahim",
        validation_alias=AliasChoices("TRADEVIEW_API_PROFILE", "API_PROFILE"),
    )

    # Quote cache: short enough to feel live, long enough not to hammer Yahoo.
    quote_cache_seconds: float = 10.0
    quote_stale_seconds: float = 900.0

    # Server-side alert evaluator. Zero active alerts means no upstream calls.
    alert_poll_seconds: float = 15.0
    # Minimum seconds between history reads for indicator alerts, per symbol
    # and timeframe. Bars are the unit of truth, not the poll.
    alert_expr_recheck_seconds: float = 60.0

    # Alert delivery channels. In-app always works. Email needs an SMTP relay
    # (host, recipient and sender). Webhook URLs are set per alert.
    alert_smtp_host: str | None = None
    alert_smtp_port: int = 587
    alert_smtp_username: str | None = None
    alert_smtp_password: str | None = None
    alert_smtp_from: str | None = None
    alert_smtp_to: str | None = None
    alert_smtp_starttls: bool = True
    alert_webhook_timeout_seconds: float = 10.0
    alert_delivery_max_attempts: int = 3
    alert_delivery_retry_seconds: float = 60.0

    @field_validator("data_dir")
    @classmethod
    def _resolve_data_dir(cls, value: Path) -> Path:
        value = Path(value)
        if not value.is_absolute():
            value = (PROJECT_ROOT / value).resolve()
        return value

    @field_validator(
        "alpaca_key_id",
        "alpaca_secret",
        "access_token",
        "session_secret",
        "mcp_token",
        "public_host",
        "alert_smtp_host",
        "alert_smtp_username",
        "alert_smtp_password",
        "alert_smtp_from",
        "alert_smtp_to",
        mode="before",
    )
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def chains(self) -> dict[str, list[str]]:
        """Ordered provider names per capability. Blank entries are dropped."""
        result: dict[str, list[str]] = {}
        defaults = _split_chain(self.provider_chain)
        overrides = {
            "candles": self.provider_chain_candles,
            "quote": self.provider_chain_quote,
            "corporate_actions": self.provider_chain_actions,
        }
        for capability in CAPABILITIES:
            override = overrides[capability]
            result[capability] = _split_chain(override) if override else list(defaults)
        return result


def _split_chain(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip().lower() for part in raw.split(",") if part.strip()]


@lru_cache
def get_settings() -> Settings:
    """Process-wide cached settings."""
    return Settings()

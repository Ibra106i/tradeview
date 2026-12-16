"""Alert delivery outbox: email (SMTP) and webhook, with retries and a log.

``AlertService`` records a fire and queues one ``alert_deliveries`` row per
channel the alert asked for. In-app is stored as delivered at once (the event
row is the in-app notification). Email and webhook rows start ``pending`` and
this service attempts them, records every failure, and retries with a growing
backoff up to ``max_attempts`` before marking the row ``failed``. A retry can
be requested through the API, which puts failed rows back in the queue.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import logging
import re
import smtplib
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Callable
from urllib.parse import urlsplit

from app.models import utc_now

log = logging.getLogger(__name__)

CHANNELS = ("in_app", "email", "webhook")


class DeliveryError(RuntimeError):
    """A delivery attempt failed and may be retried."""


class DeliveryNotConfigured(DeliveryError):
    """The channel has no server configuration; retrying will not help."""


class WebhookBlocked(DeliveryNotConfigured):
    """The webhook target is not a public internet address."""


@dataclass
class DeliveryConfig:
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_to: str | None = None
    smtp_starttls: bool = True
    smtp_timeout_seconds: float = 15.0
    webhook_timeout_seconds: float = 10.0
    max_attempts: int = 3
    retry_seconds: float = 60.0

    @property
    def email_configured(self) -> bool:
        return bool(
            self.smtp_host
            and self.smtp_to
            and (self.smtp_from or self.smtp_username)
        )

    @property
    def sender_address(self) -> str | None:
        return self.smtp_from or self.smtp_username

    def channel_status(self) -> list[dict[str, Any]]:
        return [
            {"channel": "in_app", "available": True, "configured": True},
            {
                "channel": "email",
                "available": self.email_configured,
                "configured": self.email_configured,
                "note": None if self.email_configured else "Set ALERT_SMTP_HOST, ALERT_SMTP_TO and ALERT_SMTP_FROM on the server.",
            },
            {
                "channel": "webhook",
                "available": True,
                "configured": True,
                "note": "Each webhook alert carries its own URL.",
            },
        ]

    @classmethod
    def from_settings(cls, settings: Any) -> "DeliveryConfig":
        return cls(
            smtp_host=settings.alert_smtp_host,
            smtp_port=int(settings.alert_smtp_port),
            smtp_username=settings.alert_smtp_username,
            smtp_password=settings.alert_smtp_password,
            smtp_from=settings.alert_smtp_from,
            smtp_to=settings.alert_smtp_to,
            smtp_starttls=bool(settings.alert_smtp_starttls),
            webhook_timeout_seconds=float(settings.alert_webhook_timeout_seconds),
            max_attempts=max(1, int(settings.alert_delivery_max_attempts)),
            retry_seconds=max(0.0, float(settings.alert_delivery_retry_seconds)),
        )


def _email_body(row: dict[str, Any]) -> str:
    symbol = row.get("symbol") or ""
    lines = [
        f"Alert fired for {symbol}",
        f"Condition: {row.get('condition') or row.get('expression') or row.get('kind') or 'price'}",
        f"Price: {row.get('price')}",
    ]
    if row.get("threshold") is not None:
        lines.append(f"Threshold: {row.get('threshold')}")
    if row.get("expression"):
        lines.append(f"Expression: {row.get('expression')}")
    if row.get("name"):
        lines.append(f"Name: {row.get('name')}")
    if row.get("message"):
        lines.append(f"Message: {row.get('message')}")
    if row.get("fired_at"):
        lines.append(f"Fired at: {row.get('fired_at')}")
    lines.append("")
    lines.append("Sent by Tradeview alerts.")
    return "\n".join(lines)


def _smtp_send(row: dict[str, Any], config: DeliveryConfig) -> None:
    message = EmailMessage()
    symbol = row.get("symbol") or "alert"
    message["Subject"] = f"Tradeview alert: {symbol} {row.get('name') or row.get('condition') or 'fired'}"
    message["From"] = config.sender_address or ""
    message["To"] = config.smtp_to or ""
    message.set_content(_email_body(row))
    timeout = float(config.smtp_timeout_seconds)
    if int(config.smtp_port) == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            str(config.smtp_host), int(config.smtp_port), timeout=timeout
        )
    else:
        client = smtplib.SMTP(str(config.smtp_host), int(config.smtp_port), timeout=timeout)
    try:
        client.ehlo()
        if config.smtp_starttls and int(config.smtp_port) != 465:
            client.starttls()
            client.ehlo()
        if config.smtp_username:
            client.login(config.smtp_username, config.smtp_password or "")
        client.send_message(message)
    finally:
        try:
            client.quit()
        except Exception:  # noqa: BLE001 - a failed QUIT must not hide the send result
            pass


def _webhook_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "event": "alert.fired",
        "event_id": row.get("event_id"),
        "alert_id": row.get("alert_id"),
        "symbol": row.get("symbol"),
        "kind": row.get("kind"),
        "condition": row.get("condition") or row.get("expression") or row.get("kind"),
        "expression": row.get("expression"),
        "threshold": row.get("threshold"),
        "price": row.get("price"),
        "fired_at": row.get("fired_at"),
        "name": row.get("name"),
        "message": row.get("message"),
        "channel": "webhook",
    }


_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)


def mask_webhook_target(url: Any) -> Any:
    """Keep scheme and host, hide path/query/fragment where tokens live."""
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "…"
    if parts.scheme.lower() not in ("http", "https") or not host:
        return "…"
    suffix = ":" + str(port) if port and port not in (80, 443) else ""
    hidden = bool(parts.path and parts.path != "/") or bool(parts.query) or bool(parts.fragment)
    return f"{parts.scheme}://{host}{suffix}" + ("/…" if hidden else "")


def mask_text_urls(text: Any) -> Any:
    if not isinstance(text, str) or not text:
        return text
    return _URL_RE.sub(lambda match: str(mask_webhook_target(match.group(0))), text)


def _blocked_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global


def _resolved_addresses(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        address = str(info[4][0])
        if address not in seen:
            seen.append(address)
    return seen


async def ensure_public_webhook(url: str) -> None:
    """Refuse webhook targets that resolve to a loopback, private or reserved IP.

    Checked at send time (not only on save) so a hostname that later resolves
    to an internal address cannot be used for server-side request forgery.
    """
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError as exc:
        raise DeliveryNotConfigured("webhook URL is not valid") from exc
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise DeliveryNotConfigured("webhook URL must be an http or https URL")
    if parts.username is not None or parts.password is not None:
        raise DeliveryNotConfigured("webhook URL must not include credentials")
    try:
        addresses = await asyncio.to_thread(_resolved_addresses, parts.hostname, port)
    except OSError as exc:
        raise DeliveryError(f"webhook host could not be resolved: {exc}") from exc
    if not addresses:
        raise DeliveryError("webhook host did not resolve to any address")
    if any(_blocked_address(address) for address in addresses):
        raise WebhookBlocked("webhook URL must target a public internet address")


async def _http_post_json(target: str, payload: dict[str, Any], timeout: float) -> None:
    import httpx

    await ensure_public_webhook(target)
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.post(
                target,
                json=payload,
                headers={"User-Agent": "Tradeview-Alerts/1.0", "Content-Type": "application/json"},
            )
    except Exception as exc:  # noqa: BLE001 - network errors are delivery errors
        raise DeliveryError(f"webhook request failed: {exc}") from exc
    if response.status_code >= 400:
        raise DeliveryError(f"webhook returned HTTP {response.status_code}")


class AlertDelivery:
    """Attempt pending deliveries and keep the delivery log truthful."""

    def __init__(
        self,
        store: Any,
        config: DeliveryConfig | None = None,
        *,
        clock: Callable[[], datetime] = utc_now,
        email_sender: Callable[[dict[str, Any], DeliveryConfig], Any] | None = None,
        webhook_sender: Callable[[str, dict[str, Any], float], Any] | None = None,
    ):
        self.store = store
        self.config = config or DeliveryConfig()
        self._clock = clock
        self._email_sender = email_sender or _smtp_send
        self._webhook_sender = webhook_sender or _http_post_json
        # One pass at a time: the alert loop and the retry route share this
        # delivery instance, and two passes could pick the same pending row.
        self._lock = asyncio.Lock()

    async def _call(self, fn: Callable[..., Any], *args: Any) -> Any:
        # SMTP is blocking socket I/O; run sync senders in a worker thread so a
        # slow mail server cannot freeze the event loop that serves the API.
        if inspect.iscoroutinefunction(fn):
            return await fn(*args)
        result = await asyncio.to_thread(fn, *args)
        if inspect.isawaitable(result):
            return await result
        return result

    async def process_pending(self, *, limit: int = 50) -> list[dict[str, Any]]:
        async with self._lock:
            now = self._clock()
            rows = self.store.pending_deliveries(now.isoformat(), limit=limit)
            results: list[dict[str, Any]] = []
            for row in rows:
                results.append(await self._attempt(row, now))
            return results

    async def _attempt(self, row: dict[str, Any], now: datetime) -> dict[str, Any]:
        channel = str(row.get("channel") or "")
        target = row.get("target")
        try:
            if channel == "in_app":
                return self.store.finish_delivery(row["id"], status="delivered", target="in_app")
            if channel == "email":
                if not self.config.email_configured:
                    raise DeliveryNotConfigured(
                        "email is not configured: set ALERT_SMTP_HOST, ALERT_SMTP_TO and ALERT_SMTP_FROM"
                    )
                target = self.config.smtp_to
                await self._call(self._email_sender, row, self.config)
                return self.store.finish_delivery(
                    row["id"], status="delivered", target=target
                )
            if channel == "webhook":
                if not target:
                    raise DeliveryNotConfigured("webhook URL is missing on this alert")
                await self._call(
                    self._webhook_sender,
                    str(target),
                    _webhook_payload(row),
                    float(self.config.webhook_timeout_seconds),
                )
                return self.store.finish_delivery(
                    row["id"], status="delivered", target=str(target)
                )
            raise DeliveryNotConfigured(f"unknown delivery channel {channel!r}")
        except Exception as exc:  # noqa: BLE001 - one failed send must not stop the queue
            attempts = int(row.get("attempts") or 0) + 1
            final = isinstance(exc, DeliveryNotConfigured) or attempts >= self.config.max_attempts
            next_attempt = None
            if not final:
                delay = self.config.retry_seconds * attempts
                next_attempt = (now + timedelta(seconds=delay)).isoformat()
            safe_error = mask_text_urls(str(exc))[:500]
            log.warning(
                "alert delivery %s (%s) failed on attempt %s: %s",
                row.get("id"),
                channel,
                attempts,
                safe_error,
            )
            return self.store.finish_delivery(
                row["id"],
                status="failed" if final else "pending",
                error=safe_error,
                target=target if isinstance(target, str) and target else None,
                next_attempt_at=next_attempt,
            )

    async def send_test(self, alert: dict[str, Any]) -> list[dict[str, Any]]:
        """Send one test notification on each channel without storing an event."""
        channels = alert.get("channels") or ["in_app"]
        row = {
            "alert_id": alert.get("id"),
            "event_id": None,
            "symbol": alert.get("symbol"),
            "kind": alert.get("kind") or "price",
            "condition": alert.get("condition") or "test",
            "expression": alert.get("expression"),
            "threshold": alert.get("price"),
            "price": alert.get("last_price") if alert.get("last_price") is not None else alert.get("price"),
            "fired_at": self._clock().isoformat(),
            "name": alert.get("name") or "Test alert",
            "message": alert.get("message") or "This is a test notification from Tradeview.",
        }
        results: list[dict[str, Any]] = []
        for channel in channels:
            target = alert.get("webhook_url") if channel == "webhook" else None
            try:
                if channel == "in_app":
                    results.append({"channel": channel, "status": "delivered", "target": "in_app"})
                elif channel == "email":
                    if not self.config.email_configured:
                        raise DeliveryNotConfigured("email is not configured on the server")
                    target = self.config.smtp_to
                    await self._call(self._email_sender, row, self.config)
                    results.append({"channel": channel, "status": "delivered", "target": target})
                elif channel == "webhook":
                    if not target:
                        raise DeliveryNotConfigured("webhook URL is missing")
                    await self._call(
                        self._webhook_sender,
                        str(target),
                        _webhook_payload(row),
                        float(self.config.webhook_timeout_seconds),
                    )
                    results.append(
                        {
                            "channel": channel,
                            "status": "delivered",
                            "target": mask_webhook_target(str(target)),
                        }
                    )
                else:
                    results.append({"channel": channel, "status": "failed", "error": "unknown channel"})
            except Exception as exc:  # noqa: BLE001 - report each channel separately
                results.append(
                    {
                        "channel": channel,
                        "status": "failed",
                        "target": mask_webhook_target(target) if channel == "webhook" else target,
                        "error": mask_text_urls(str(exc))[:500],
                    }
                )
        return results


__all__ = [
    "AlertDelivery",
    "CHANNELS",
    "DeliveryConfig",
    "DeliveryError",
    "DeliveryNotConfigured",
    "WebhookBlocked",
    "ensure_public_webhook",
    "mask_text_urls",
    "mask_webhook_target",
]

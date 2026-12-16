"""Per-profile application state: paper account, watchlists, alerts.

Splitting by profile is done with one sqlite file per profile rather than an
``owner`` column on every table. That keeps the existing single-account ledger
code (``paper_accounts`` is constrained to one row) correct, makes isolation a
filesystem fact instead of a query condition that can be forgotten, and lets the
two profiles be reset independently.

Market data is shared: candles and corporate actions are identical for both
profiles, so those stay in the root data directory.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.accounts import DEFAULT_PROFILE, PROFILES, PROFILE_BY_SLUG
from app.services.alert_delivery import AlertDelivery, DeliveryConfig
from app.services.alerts import AlertService
from app.services.paper import PaperService
from app.services.quotes import QuoteService
from app.storage.alerts import AlertStore
from app.storage.drawings import DrawingStore
from app.storage.paper import PaperStore
from app.storage.state_db import StateDB

log = logging.getLogger(__name__)

# Every profile starts with this much virtual cash.
STARTING_CASH = 100_000.0


@dataclass
class ProfileState:
    slug: str
    display: str
    db: StateDB
    paper_store: PaperStore
    paper: PaperService
    alert_store: AlertStore
    alerts: AlertService
    drawing_store: DrawingStore

    def ensure_account(self) -> dict[str, Any] | None:
        """Create the starting paper account if this profile has none yet."""
        if self.paper_store.get_account() is not None:
            return None
        account = self.paper_store.create_account(STARTING_CASH)
        log.info("paper account created for %s: %.0f USD", self.slug, STARTING_CASH)
        return account


def _profile_db(data_dir: Path, slug: str) -> Path:
    return Path(data_dir) / "profiles" / f"{slug}.db"


def _migrate_legacy_state(data_dir: Path, slug: str) -> None:
    """Move an existing single-user ``state.db`` into a profile on first boot.

    Before profiles existed, watchlists, alerts and the paper account lived in
    ``<data>/state.db``. The owner profile inherits that file so nothing is lost
    on the upgrade. Copy rather than move: the old file is harmless and leaves a
    fallback if the boot is interrupted.
    """
    legacy = Path(data_dir) / "state.db"
    target = _profile_db(data_dir, slug)
    if not legacy.is_file() or target.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        source = sqlite3.connect(legacy)
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        log.info("migrated %s to profile %s", legacy, slug)
    except sqlite3.Error as exc:  # pragma: no cover - corrupt legacy file
        log.warning("could not migrate %s (%s); starting a fresh profile db", legacy, exc)
        for leftover in (target, Path(f"{target}-wal"), Path(f"{target}-shm")):
            leftover.unlink(missing_ok=True)


def build_profiles(
    data_dir: Path,
    quotes: QuoteService,
    history: Any | None = None,
    *,
    recheck_seconds: float = 0.0,
    delivery_config: DeliveryConfig | None = None,
) -> dict[str, ProfileState]:
    """Open one set of stores and services per profile."""
    _migrate_legacy_state(data_dir, DEFAULT_PROFILE)
    profiles: dict[str, ProfileState] = {}
    for profile in PROFILES:
        path = _profile_db(data_dir, profile.slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        paper_store = PaperStore(path)
        alert_store = AlertStore(path)
        drawing_store = DrawingStore(path)
        delivery = AlertDelivery(alert_store, delivery_config)
        profiles[profile.slug] = ProfileState(
            slug=profile.slug,
            display=profile.name,
            db=StateDB(path),
            paper_store=paper_store,
            paper=PaperService(paper_store, quotes),
            alert_store=alert_store,
            drawing_store=drawing_store,
            alerts=AlertService(
                alert_store,
                quotes,
                history=history,
                delivery=delivery,
                recheck_seconds=recheck_seconds,
            ),
        )
    return profiles


def for_request(request: Any) -> ProfileState:
    """The profile the current request acts as.

    The auth middleware puts the signed profile in ``request.state.profile``.
    Bearer clients (MCP, scripts) resolve to ``TRADEVIEW_API_PROFILE`` instead.
    """
    slug = getattr(request.state, "profile", None) or DEFAULT_PROFILE
    return request.app.state.profiles.get(slug) or request.app.state.profiles[DEFAULT_PROFILE]


def resolve(slug: str | None) -> str:
    return slug if slug in PROFILE_BY_SLUG else DEFAULT_PROFILE


__all__ = ["ProfileState", "STARTING_CASH", "build_profiles", "for_request", "resolve"]

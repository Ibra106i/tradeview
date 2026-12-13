"""Two named profiles, each claimed once with a username and password.

This terminal is personal, but it has two people on it. Rather than an open
registration system, there are exactly two profiles; each can be claimed once and
then requires its own username and password at every sign-in.

Passwords are stored as salted ``scrypt`` digests. Nothing reversible is kept and
no password is ever logged. The username is unique across both profiles, so
``johnny`` cannot claim the name ``ibrahim`` already uses.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEME = "scrypt"
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
DK_LEN = 32
# OpenSSL's default cap is too low for n=2**14, r=8; ask for explicit headroom.
MAXMEM = 64 * 1024 * 1024

USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,24}$")
MIN_PASSWORD = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    profile       TEXT PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    last_login_at TEXT
);
"""


@dataclass(frozen=True, slots=True)
class Profile:
    """A fixed slot on the terminal. Not created or deleted at runtime."""

    slug: str
    name: str
    tagline: str
    accent: str

    @property
    def initial(self) -> str:
        return self.name[:1].upper()


# Order is the order the cards appear on the sign-in page.
PROFILES: tuple[Profile, ...] = (
    Profile("ibrahim", "Ibrahim", "Owner · full access", "#d8b25a"),
    Profile("johnny", "Johnny", "Guest · full access", "#4fa98a"),
)
PROFILE_BY_SLUG: dict[str, Profile] = {p.slug: p for p in PROFILES}
DEFAULT_PROFILE = "ibrahim"


class AccountError(ValueError):
    code = "account_error"


class InvalidUsername(AccountError):
    code = "invalid_username"


class WeakPassword(AccountError):
    code = "weak_password"


class ProfileClaimed(AccountError):
    code = "profile_claimed"


class UsernameTaken(AccountError):
    code = "username_taken"


class InvalidCredentials(AccountError):
    code = "invalid_credentials"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Return ``scrypt$n$r$p$salt$hash``. Salt is random unless pinned in tests."""
    if len(password) < MIN_PASSWORD:
        raise WeakPassword(f"Password must be at least {MIN_PASSWORD} characters")
    salt = salt if salt is not None else os.urandom(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=DK_LEN,
        maxmem=MAXMEM,
    )
    return f"{SCHEME}${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(derived)}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time check against a stored digest. False on any malformation."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != SCHEME:
            return False
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_unb64(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(_unb64(digest)),
            maxmem=MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, _unb64(digest))


def normalize_username(value: str) -> str:
    username = (value or "").strip()
    if not USERNAME_RE.match(username):
        raise InvalidUsername(
            "Username must be 3–24 characters, using letters, numbers, dot, dash or underscore"
        )
    return username


@dataclass(frozen=True, slots=True)
class Account:
    profile: str
    username: str
    created_at: str


class AccountStore:
    """Credentials live in their own sqlite file, apart from market data."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    # ------------------------------------------------------------------ reads
    def get(self, profile: str) -> Account | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT profile, username, created_at FROM accounts WHERE profile = ?",
                (profile,),
            ).fetchone()
        return Account(**dict(row)) if row else None

    def claimed(self) -> dict[str, bool]:
        with self._connect() as connection:
            rows = connection.execute("SELECT profile FROM accounts").fetchall()
        taken = {row["profile"] for row in rows}
        return {profile.slug: profile.slug in taken for profile in PROFILES}

    # ----------------------------------------------------------------- writes
    def register(self, profile: str, username: str, password: str) -> Account:
        """Claim a profile. Fails if the profile or the username is taken."""
        if profile not in PROFILE_BY_SLUG:
            raise InvalidUsername("Unknown profile")
        username = normalize_username(username)
        digest = hash_password(password)  # validates length before touching sqlite
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM accounts WHERE profile = ?", (profile,)
            ).fetchone():
                raise ProfileClaimed("That profile has already been set up. Sign in instead.")
            if connection.execute(
                "SELECT 1 FROM accounts WHERE username = ? COLLATE NOCASE", (username,)
            ).fetchone():
                raise UsernameTaken("That username is already taken")
            try:
                connection.execute(
                    "INSERT INTO accounts (profile, username, password_hash, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (profile, username, digest, now),
                )
            except sqlite3.IntegrityError as exc:  # pragma: no cover - race
                raise ProfileClaimed("That profile has already been set up") from exc
        return Account(profile=profile, username=username, created_at=now)

    def verify(self, profile: str, username: str, password: str) -> Account | None:
        """Check username *and* password. The username must belong to the profile.

        A profile is only reachable with the exact username registered for it, so
        knowing the other person's username does not open this profile.
        """
        with self._connect() as connection:
            row = connection.execute(
                "SELECT profile, username, password_hash, created_at "
                "FROM accounts WHERE profile = ?",
                (profile,),
            ).fetchone()
        if row is None:
            # Spend comparable time so a missing profile is not distinguishable.
            verify_password(password, hash_password("!" * MIN_PASSWORD, salt=b"0" * 16))
            return None
        username_matches = hmac.compare_digest(
            row["username"].lower().encode(), (username or "").strip().lower().encode()
        )
        password_matches = verify_password(password or "", row["password_hash"])
        if not (username_matches and password_matches):
            return None
        return Account(
            profile=row["profile"], username=row["username"], created_at=row["created_at"]
        )

    def touch_login(self, profile: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute(
                "UPDATE accounts SET last_login_at = ? WHERE profile = ?", (now, profile)
            )


__all__ = [
    "Account",
    "AccountError",
    "AccountStore",
    "DEFAULT_PROFILE",
    "InvalidCredentials",
    "InvalidUsername",
    "PROFILES",
    "PROFILE_BY_SLUG",
    "Profile",
    "ProfileClaimed",
    "UsernameTaken",
    "WeakPassword",
    "hash_password",
    "normalize_username",
    "verify_password",
]

"""Profile credentials: scrypt hashing, one claim per profile, unique usernames."""

from __future__ import annotations

import sqlite3

import pytest

from app.accounts import (
    PROFILE_BY_SLUG,
    PROFILES,
    AccountStore,
    InvalidUsername,
    ProfileClaimed,
    UsernameTaken,
    WeakPassword,
    hash_password,
    normalize_username,
    verify_password,
)

PASSWORD = "correct horse battery"


@pytest.fixture()
def store(tmp_path) -> AccountStore:
    return AccountStore(tmp_path / "accounts.db")


# ------------------------------------------------------------------- hashing
def test_passwords_are_salted_scrypt_digests():
    first = hash_password(PASSWORD)
    second = hash_password(PASSWORD)
    assert first.startswith("scrypt$16384$8$1$")
    assert first != second  # a fresh salt every time
    assert PASSWORD not in first
    assert verify_password(PASSWORD, first) is True
    assert verify_password("wrong password", first) is False


def test_a_malformed_digest_never_matches():
    assert verify_password(PASSWORD, "") is False
    assert verify_password(PASSWORD, "bcrypt$whatever") is False
    assert verify_password(PASSWORD, "scrypt$notanint$8$1$aa$bb") is False
    assert verify_password(PASSWORD, "scrypt$16384$8$1$!!!$!!!") is False


def test_short_passwords_are_refused():
    with pytest.raises(WeakPassword):
        hash_password("short")


# ----------------------------------------------------------------- usernames
def test_usernames_are_normalised_and_validated():
    assert normalize_username("  johnny_2  ") == "johnny_2"
    for bad in ("", "ab", "has space", "emoji🙂", "x" * 25, "semi;colon"):
        with pytest.raises(InvalidUsername):
            normalize_username(bad)


# --------------------------------------------------------------------- store
def test_registering_a_profile_stores_no_plaintext(store, tmp_path):
    account = store.register("ibrahim", "ibrahim", PASSWORD)
    assert account.profile == "ibrahim"
    assert account.username == "ibrahim"
    assert store.get("ibrahim") == account

    raw = (tmp_path / "accounts.db").read_bytes()
    assert PASSWORD.encode() not in raw


def test_claimed_reports_each_profile(store):
    assert store.claimed() == {"ibrahim": False, "johnny": False}
    store.register("johnny", "johnny", PASSWORD)
    assert store.claimed() == {"ibrahim": False, "johnny": True}


def test_a_profile_can_only_be_claimed_once(store):
    store.register("ibrahim", "ibrahim", PASSWORD)
    with pytest.raises(ProfileClaimed):
        store.register("ibrahim", "someoneelse", PASSWORD)


def test_usernames_are_unique_across_profiles_case_insensitively(store):
    store.register("ibrahim", "Ibrahim", PASSWORD)
    with pytest.raises(UsernameTaken):
        store.register("johnny", "ibRAhim", PASSWORD)


def test_unknown_profiles_cannot_be_claimed(store):
    with pytest.raises(InvalidUsername):
        store.register("intruder", "intruder", PASSWORD)


def test_verify_needs_the_username_registered_for_that_profile(store):
    store.register("ibrahim", "ibrahim", PASSWORD)
    store.register("johnny", "johnny", PASSWORD)

    assert store.verify("ibrahim", "ibrahim", PASSWORD) is not None
    # The other person's username does not open this profile.
    assert store.verify("ibrahim", "johnny", PASSWORD) is None
    assert store.verify("johnny", "ibrahim", PASSWORD) is None
    assert store.verify("ibrahim", "ibrahim", "wrong password") is None


def test_verify_on_an_unclaimed_profile_is_none(store):
    assert store.verify("johnny", "johnny", PASSWORD) is None


def test_touch_login_records_the_time(store):
    store.register("ibrahim", "ibrahim", PASSWORD)
    store.touch_login("ibrahim")
    connection = sqlite3.connect(store.path)
    try:
        stamp = connection.execute(
            "SELECT last_login_at FROM accounts WHERE profile = 'ibrahim'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert stamp


def test_the_profile_catalogue_is_fixed():
    assert [p.slug for p in PROFILES] == ["ibrahim", "johnny"]
    assert PROFILE_BY_SLUG["johnny"].name == "Johnny"

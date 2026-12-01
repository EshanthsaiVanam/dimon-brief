"""UT credential storage: OS keyring only, never files or logs."""

from __future__ import annotations

import sys
import types

import pytest

from app.auth import credentials


class FakeKeyringErrors:
    class PasswordDeleteError(Exception):
        pass


@pytest.fixture
def fake_keyring(monkeypatch):
    store: dict[tuple[str, str], str] = {}
    module = types.ModuleType("keyring")

    def set_password(service, key, value):
        store[(service, key)] = value

    def get_password(service, key):
        return store.get((service, key))

    def delete_password(service, key):
        if (service, key) not in store:
            raise FakeKeyringErrors.PasswordDeleteError()
        del store[(service, key)]

    module.set_password = set_password
    module.get_password = get_password
    module.delete_password = delete_password
    module.errors = FakeKeyringErrors
    monkeypatch.setitem(sys.modules, "keyring", module)
    return store


class TestCredentialStore:
    def test_round_trip(self, fake_keyring):
        credentials.store_ut_credentials("abc123", "hunter2-example")  # invented
        assert credentials.load_ut_credentials() == ("abc123", "hunter2-example")

    def test_missing_returns_none(self, fake_keyring):
        assert credentials.load_ut_credentials() is None

    def test_empty_values_rejected(self, fake_keyring):
        with pytest.raises(ValueError):
            credentials.store_ut_credentials("", "pw")
        with pytest.raises(ValueError):
            credentials.store_ut_credentials("eid", "")

    def test_clear_removes_both_entries(self, fake_keyring):
        credentials.store_ut_credentials("abc123", "pw-example")
        assert credentials.clear_ut_credentials() is True
        assert credentials.load_ut_credentials() is None
        assert not fake_keyring

    def test_clear_when_empty_is_calm(self, fake_keyring):
        assert credentials.clear_ut_credentials() is False

    def test_broken_keyring_degrades_to_none(self, monkeypatch):
        module = types.ModuleType("keyring")

        def broken(*args):
            raise OSError("no vault")

        module.get_password = broken
        module.errors = FakeKeyringErrors
        monkeypatch.setitem(sys.modules, "keyring", module)
        assert credentials.load_ut_credentials() is None

import sqlite3

import pytest

from scripts.chatbot_store import SettingsStore

SECRET = "s" * 32


def test_plain_and_secret_values_round_trip(tmp_path):
    store = SettingsStore(str(tmp_path / "s.db"), SECRET)
    store.set("app", {"id": 1, "slug": "x"})
    store.set("keys", {"pem": "PRIVATE"}, secret=True)
    assert store.get("app") == {"id": 1, "slug": "x"}
    assert store.get("keys") == {"pem": "PRIVATE"}
    assert store.get("missing", "dflt") == "dflt"


def test_secret_values_are_encrypted_on_disk(tmp_path):
    path = str(tmp_path / "s.db")
    SettingsStore(path, SECRET).set("keys", {"pem": "PRIVATE-KEY-TEXT"}, secret=True)
    raw = sqlite3.connect(path).execute("SELECT value FROM settings WHERE key='keys'").fetchone()[0]
    assert "PRIVATE-KEY-TEXT" not in raw


def test_values_survive_reopening(tmp_path):
    path = str(tmp_path / "s.db")
    SettingsStore(path, SECRET).set("keys", ["a"], secret=True)
    assert SettingsStore(path, SECRET).get("keys") == ["a"]


def test_wrong_secret_reads_secret_values_as_missing(tmp_path):
    path = str(tmp_path / "s.db")
    SettingsStore(path, SECRET).set("keys", {"pem": "P"}, secret=True)
    SettingsStore(path, SECRET).set("plain", 5)
    other = SettingsStore(path, "t" * 32)
    assert other.get("keys") is None
    assert other.get("plain") == 5


def test_overwrite_and_delete():
    store = SettingsStore(":memory:", SECRET)
    store.set("k", "secret-value", secret=True)
    store.set("k", "plain-value")
    assert store.get("k") == "plain-value"
    store.delete("k")
    assert store.get("k") is None


def test_secret_is_required():
    with pytest.raises(ValueError):
        SettingsStore(":memory:", "")

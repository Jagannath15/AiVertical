"""Settings the admin page manages (GitHub App credentials, admin users),
kept in a small SQLite file on the chatbot_data volume.

Secret values are encrypted at rest with a key derived from
CHATBOT_SESSION_SECRET: a copy of the database file alone (a backup, a
volume snapshot) does not reveal the GitHub App's private key. The flip
side: changing CHATBOT_SESSION_SECRET makes stored secrets unreadable.
They then read as missing (logged), and an admin re-creates the App.
"""
import base64
import json
import logging
import sqlite3
import threading
import time

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("chatbot")

_KDF_INFO = b"aivertical-settings-store-v1"


def _fernet(secret: str) -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KDF_INFO).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


class SettingsStore:
    """Key -> JSON value. `secret=True` values are encrypted. Thread-safe:
    one connection shared under a lock (the chatbot is one process, and
    these are a handful of tiny rows)."""

    def __init__(self, path: str, secret: str):
        if not secret:
            raise ValueError("a secret is required to encrypt stored settings")
        self._fernet = _fernet(secret)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        with self._lock, self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS settings ("
                " key TEXT PRIMARY KEY, value TEXT NOT NULL,"
                " secret INTEGER NOT NULL, updated_at REAL NOT NULL)")

    def get(self, key: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT value, secret FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        value, secret = row
        if secret:
            try:
                value = self._fernet.decrypt(value.encode()).decode()
            except InvalidToken:
                log.error("stored setting %r can't be decrypted (CHATBOT_SESSION_SECRET changed?); "
                          "treating it as missing", key)
                return default
        return json.loads(value)

    def set(self, key: str, value, secret: bool = False) -> None:
        text = json.dumps(value)
        if secret:
            text = self._fernet.encrypt(text.encode()).decode()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO settings (key, value, secret, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
                " secret = excluded.secret, updated_at = excluded.updated_at",
                (key, text, int(secret), time.time()))

    def delete(self, key: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM settings WHERE key = ?", (key,))

"""Encrypted credentials, friend cache and account-specific notification choices."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def private_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


class Store:
    def __init__(self, directory: Path, master_key: str = ""):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        key_path = directory / "credential.key"
        if master_key:
            import base64
            key = base64.urlsafe_b64decode(master_key)
            if len(key) != 32:
                raise ValueError("BNET_MASTER_KEY 必须是 base64 编码的 32 字节密钥")
        elif key_path.exists():
            key = key_path.read_bytes()
        else:
            key = AESGCM.generate_key(bit_length=256)
            private_write(key_path, key)
        self.cipher = AESGCM(key)
        self.db = sqlite3.connect(directory / "cache.sqlite3")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS friends (owner TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notify_friends (
                owner TEXT NOT NULL, peer TEXT NOT NULL, PRIMARY KEY(owner,peer));
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, payload TEXT NOT NULL);
        """)
        # Existing selections enabled both kinds. Add columns once so upgrades
        # preserve that behavior without re-enabling choices on later reloads.
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(notify_friends)")}
        for category in ("bnet", "game"):
            if category not in columns:
                self.db.execute(f"ALTER TABLE notify_friends ADD COLUMN {category} INTEGER NOT NULL DEFAULT 1")
        self.db.commit()

    def ticket(self) -> str:
        path = self.directory / "credential.bin"
        if not path.exists():
            return ""
        raw = path.read_bytes()
        return self.cipher.decrypt(raw[:12], raw[12:], b"maibot.battlenet.v1").decode()

    def save_ticket(self, ticket: str) -> None:
        nonce = os.urandom(12)
        private_write(self.directory / "credential.bin",
                      nonce + self.cipher.encrypt(nonce, ticket.encode(), b"maibot.battlenet.v1"))

    def clear_ticket(self) -> None:
        (self.directory / "credential.bin").unlink(missing_ok=True)


    def save_friends(self, owner: str, friends: list[dict]) -> None:
        self.db.execute("INSERT OR REPLACE INTO friends VALUES (?,?)", (owner, json.dumps(friends, ensure_ascii=False)))
        self.db.commit()

    def friends(self, owner: str) -> list[dict]:
        row = self.db.execute("SELECT payload FROM friends WHERE owner=?", (owner,)).fetchone()
        return json.loads(row[0]) if row else []

    def notify_friends(self, owner: str, category: str = "all") -> list[str]:
        if category not in ("all", "bnet", "game"):
            raise ValueError("推送类型必须是战网、游戏或全部")
        condition = "(bnet=1 OR game=1)" if category == "all" else f"{category}=1"
        return [row[0] for row in self.db.execute(
            f"SELECT peer FROM notify_friends WHERE owner=? AND {condition} ORDER BY peer", (owner,))]

    def set_notify_friend(self, owner: str, peer: str, enabled: bool, category: str = "all") -> None:
        if category not in ("all", "bnet", "game"):
            raise ValueError("推送类型必须是战网、游戏或全部")
        self.db.execute("INSERT OR IGNORE INTO notify_friends (owner,peer,bnet,game) VALUES (?,?,0,0)", (owner, peer))
        for column in (("bnet", "game") if category == "all" else (category,)):
            self.db.execute(f"UPDATE notify_friends SET {column}=? WHERE owner=? AND peer=?", (int(enabled), owner, peer))
        self.db.execute("DELETE FROM notify_friends WHERE owner=? AND peer=? AND bnet=0 AND game=0", (owner, peer))
        self.db.commit()

    def setting(self, name: str, default=None):
        row = self.db.execute("SELECT payload FROM settings WHERE name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def save_setting(self, name: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (name, json.dumps(value, ensure_ascii=False)))
        self.db.commit()


    def close(self) -> None:
        self.db.close()

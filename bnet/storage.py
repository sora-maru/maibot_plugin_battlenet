"""Encrypted credentials and account-scoped bounded local cache."""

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
            CREATE TABLE IF NOT EXISTS messages (
                owner TEXT NOT NULL, mid TEXT NOT NULL, peer TEXT NOT NULL,
                ts REAL NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner,mid));
            CREATE INDEX IF NOT EXISTS messages_peer ON messages(owner,peer,ts);
            CREATE TABLE IF NOT EXISTS friends (owner TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outgoing (
                owner TEXT NOT NULL, request_id TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(owner,request_id));
        """)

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

    def add_message(self, owner: str, item: dict) -> bool:
        # No synthetic platform IDs: missing IDs cannot safely deduplicate a push.
        if not item.get("id"):
            return False
        cursor = self.db.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
                                 (owner, item["id"], item["peer"], item["time"], json.dumps(item, ensure_ascii=False)))
        self.db.execute("DELETE FROM messages WHERE owner=? AND mid NOT IN "
                        "(SELECT mid FROM messages WHERE owner=? ORDER BY ts DESC LIMIT 10000)", (owner, owner))
        self.db.commit()
        return cursor.rowcount == 1

    def messages(self, owner: str, peer: str = "", limit: int = 100) -> list[dict]:
        args = [owner]
        sql = "SELECT payload FROM messages WHERE owner=?"
        if peer:
            sql += " AND peer=?"
            args.append(peer)
        sql += " ORDER BY ts DESC LIMIT ?"
        return [json.loads(row[0]) for row in self.db.execute(sql, (*args, min(max(limit, 1), 200)))]

    def save_friends(self, owner: str, friends: list[dict]) -> None:
        self.db.execute("INSERT OR REPLACE INTO friends VALUES (?,?)", (owner, json.dumps(friends, ensure_ascii=False)))
        self.db.commit()

    def friends(self, owner: str) -> list[dict]:
        row = self.db.execute("SELECT payload FROM friends WHERE owner=?", (owner,)).fetchone()
        return json.loads(row[0]) if row else []

    def clear_history(self, owner: str) -> None:
        self.db.execute("DELETE FROM messages WHERE owner=?", (owner,))
        self.db.commit()

    def reserve_send(self, owner: str, request_id: str) -> tuple[bool, dict]:
        pending = {"success": False, "error": "投递状态待确认，不自动重发"}
        cursor = self.db.execute("INSERT OR IGNORE INTO outgoing VALUES (?,?,?)",
                                 (owner, request_id, json.dumps(pending, ensure_ascii=False)))
        self.db.commit()
        row = self.db.execute("SELECT payload FROM outgoing WHERE owner=? AND request_id=?",
                              (owner, request_id)).fetchone()
        return cursor.rowcount == 1, json.loads(row[0])

    def finish_send(self, owner: str, request_id: str, result: dict) -> None:
        self.db.execute("UPDATE outgoing SET payload=? WHERE owner=? AND request_id=?",
                        (json.dumps(result, ensure_ascii=False), owner, request_id))
        self.db.commit()

    def close(self) -> None:
        self.db.close()

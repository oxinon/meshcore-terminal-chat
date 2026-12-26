"""Local message history for meshchat (SQLite, unencrypted).

The file is only readable by the current user. Problems with it must never
stop the chat itself: on the first error the history switches itself off,
and `error` says why.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time


def default_path():
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "meshchat", "history.db")


def channel_id(name, secret_hex):
    """Identifies a channel independently of its slot, which may be reused
    for another channel later. Hashed so that the key is not stored."""
    return "ch:" + hashlib.sha256(f"{name}\0{secret_hex or ''}".encode("utf-8")).hexdigest()[:32]


class History:
    def __init__(self, path, days):
        self.days = days
        self.error = None
        self._db = None
        self._backup = path + ".before-dm-split"
        self._lock = threading.Lock()
        if days > 0:
            self._run(lambda: self._open(path))

    @property
    def enabled(self):
        return self._db is not None

    def _open(self, path):
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, mode=0o700, exist_ok=True)
        # Create the file ourselves so it is never readable by others.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        os.chmod(path, 0o600)
        db = sqlite3.connect(path, timeout=2, check_same_thread=False)
        db.execute("PRAGMA secure_delete = ON")   # overwrite deleted messages
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, chat TEXT NOT NULL, saved_at REAL NOT NULL,
                ts REAL NOT NULL, kind TEXT NOT NULL, sender TEXT, text TEXT NOT NULL,
                meta TEXT NOT NULL, unread INTEGER NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS messages_chat ON messages (chat, id)")
        self._db = db
        self._split_dms()
        self._close_pending()

    def _close_pending(self):
        """Messages still waiting for a confirmation when meshchat was closed."""
        rows = self._db.execute("SELECT id, meta FROM messages WHERE kind = 'out' "
                                "AND meta LIKE '%\"pending\"%'").fetchall()
        with self._db:
            for row_id, meta in rows:
                meta = json.loads(meta)
                if meta.get("status") == "pending":
                    meta.update(status="unconfirmed", note="no confirmation")
                    self._db.execute("UPDATE messages SET meta = ? WHERE id = ?", (json.dumps(meta), row_id))

    def _split_dms(self):
        """Earlier versions kept all direct messages in one chat "DM". Moves
        them to one chat per contact, after making a copy of the file."""
        rows = self._db.execute("SELECT id, sender, meta FROM messages "
                                "WHERE chat = 'DM' AND kind IN ('in', 'out')").fetchall()
        if not rows:
            return
        os.close(os.open(self._backup, os.O_CREAT | os.O_TRUNC | os.O_RDWR, 0o600))
        copy = sqlite3.connect(self._backup)
        try:
            self._db.backup(copy)
        finally:
            copy.close()
        with self._db:
            for row_id, sender, meta in rows:
                peer = json.loads(meta).get("peer")
                if not peer and re.fullmatch("[0-9a-f]{12}", sender or ""):
                    peer = sender   # unknown senders were shown by their key
                self._db.execute("UPDATE messages SET chat = ? WHERE id = ?",
                                 ("dm:" + (peer or "unknown"), row_id))

    def _run(self, action, default=None):
        with self._lock:
            try:
                return action()
            except (OSError, sqlite3.Error, ValueError) as e:
                logging.error("Message history switched off: %s", e)
                self.error = str(e)
                if self._db is not None:
                    self._db.close()
                    self._db = None
                return default

    def _write(self, sql, args):
        def action():
            if self._db is not None:
                with self._db:
                    return self._db.execute(sql, args).lastrowid
        return self._run(action)

    def prune(self):
        self._write("DELETE FROM messages WHERE saved_at < ?", (time.time() - self.days * 86400,))
        try:   # the copy must not outlive the messages in it
            if self.enabled and os.path.getmtime(self._backup) < time.time() - self.days * 86400:
                os.remove(self._backup)
        except OSError:
            pass   # usually: there is none

    def add(self, chat, msg, unread):
        """Returns the id of the saved message, None if it was not saved."""
        return self._write(
            "INSERT INTO messages (chat, saved_at, ts, kind, sender, text, meta, unread) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (chat, time.time(), msg["ts"], msg["kind"], msg["sender"], msg["text"],
             json.dumps(msg["meta"]), int(unread)))

    def set_meta(self, message_id, meta):
        self._write("UPDATE messages SET meta = ? WHERE id = ?", (json.dumps(meta), message_id))

    def delete_message(self, message_id):
        self._write("DELETE FROM messages WHERE id = ?", (message_id,))

    def mark_read(self, chat):
        self._write("UPDATE messages SET unread = 0 WHERE chat = ? AND unread = 1", (chat,))

    def delete_chat(self, chat):
        self._write("DELETE FROM messages WHERE chat = ?", (chat,))

    def rename_chat(self, old, new):
        self._write("UPDATE messages SET chat = ? WHERE chat = ?", (new, old))

    def dm_chats(self):
        def action():
            if self._db is None:
                return []
            return [r[0] for r in self._db.execute("SELECT DISTINCT chat FROM messages WHERE chat LIKE 'dm:%'")]
        return self._run(action, [])

    _COLUMNS = "ts, kind, sender, text, meta, id"

    @staticmethod
    def _message(row):
        return {"ts": row[0], "kind": row[1], "sender": row[2], "text": row[3],
                "meta": json.loads(row[4]), "id": row[5]}

    def page(self, chat, before=None, after=None, limit=200):
        """The messages right before or right after an id, oldest first."""
        def action():
            if self._db is None:
                return []
            limits, order = ("id < ?", "DESC") if before is not None else ("id > ?", "ASC")
            rows = self._db.execute(
                f"SELECT {self._COLUMNS} FROM messages WHERE chat = ? AND {limits} ORDER BY id {order} LIMIT ?",
                (chat, before if before is not None else after, limit)).fetchall()
            return [self._message(r) for r in (rows[::-1] if before is not None else rows)]
        return self._run(action, [])

    def search(self, query, chats, limit):
        """[(chat, message)], newest first. Ignores case, also of umlauts."""
        query = query.casefold()
        def action():
            if self._db is None or not chats:
                return []
            self._db.create_function("contains_query", 1, lambda text: query in text.casefold())
            rows = self._db.execute(
                f"SELECT {self._COLUMNS}, chat FROM messages WHERE kind != 'sys' "
                f"AND chat IN ({','.join('?' * len(chats))}) AND contains_query(text) "
                "ORDER BY id DESC LIMIT ?", (*chats, limit)).fetchall()
            return [(r[-1], self._message(r)) for r in rows]
        return self._run(action, [])

    def load(self, chat, limit):
        """Returns (messages oldest first, number of unread, any unread mention)."""
        def action():
            if self._db is None:
                return [], 0, False
            rows = self._db.execute(
                f"SELECT {self._COLUMNS}, unread FROM messages "
                "WHERE chat = ? ORDER BY id DESC LIMIT ?", (chat, limit)).fetchall()[::-1]
            messages = [self._message(r) for r in rows]
            mention = any(r[-1] and m["meta"].get("mention") for r, m in zip(rows, messages))
            return messages, sum(r[-1] for r in rows), mention
        return self._run(action, ([], 0, False))

    def close(self):
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

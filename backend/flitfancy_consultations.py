"""Private append-only record of Firefly's external model consultations."""

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from flitfancy_model_attachments import encoded_image, read_attachments


def default_path():
    explicit = os.environ.get("FLITFANCY_CONSULT_DB_PATH")
    if explicit:
        return Path(explicit)
    database = os.environ.get("FLITFANCY_DB_PATH")
    return (Path(database).parent if database else Path(__file__).resolve().parent / "data") / "model-consultations.sqlite3"


class ConsultationStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else default_path()

    def _connect(self, create=False):
        if not create and not self.path.is_file():
            return None
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path), timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        if create:
            connection.execute("""CREATE TABLE IF NOT EXISTS consultation_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                consultation_id TEXT NOT NULL,
                at TEXT NOT NULL,
                phase TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                content TEXT NOT NULL,
                turn_id TEXT NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS consultation_attachments (
                id TEXT PRIMARY KEY, consultation_id TEXT NOT NULL, event_seq INTEGER NOT NULL,
                name TEXT NOT NULL, mime TEXT NOT NULL, data BLOB NOT NULL
            )""")
            connection.commit()
        return connection

    def record(self, phase, content, *, consultation_id=None, provider="", model="", turn_id="", attachments=None):
        if phase not in {"question", "answer", "error"} or not isinstance(content, str) or not content.strip():
            raise ValueError("invalid consultation event")
        identifier = consultation_id or uuid4().hex
        if not isinstance(identifier, str) or len(identifier) > 80:
            raise ValueError("invalid consultation id")
        files = read_attachments(attachments, output=phase == "answer")
        if files and phase == "error":
            raise ValueError("error events cannot contain attachments")
        connection = self._connect(create=True)
        try:
            cursor = connection.execute(
                "INSERT INTO consultation_events(consultation_id, at, phase, provider, model, content, turn_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (identifier, datetime.now(timezone.utc).isoformat(), phase, str(provider)[:60], str(model)[:160], content, str(turn_id)[:120]),
            )
            for file in files:
                connection.execute("INSERT INTO consultation_attachments(id, consultation_id, event_seq, name, mime, data) VALUES (?, ?, ?, ?, ?, ?)",
                                   (file["id"], identifier, cursor.lastrowid, file["name"], file["mime"], file["bytes"]))
            connection.commit()
        finally:
            connection.close()
        return identifier

    def list_events(self, after=0, limit=40):
        after = int(after)
        limit = min(100, max(1, int(limit)))
        if after < 0:
            raise ValueError("invalid consultation cursor")
        connection = self._connect()
        if connection is None:
            return []
        try:
            if after:
                rows = connection.execute(
                    "SELECT * FROM consultation_events WHERE seq > ? ORDER BY seq ASC LIMIT ?", (after, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM (SELECT * FROM consultation_events ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC", (limit,),
                ).fetchall()
            has_files = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='consultation_attachments'").fetchone() is not None
            events = [dict(row) for row in rows]
            for event in events:
                files = connection.execute("SELECT id, name, mime, length(data) AS size FROM consultation_attachments WHERE consultation_id = ? AND event_seq = ? ORDER BY rowid",
                                           (event["consultation_id"], event["seq"])).fetchall() if has_files else []
                event["attachments"] = [dict(file) for file in files]
            return events
        finally:
            connection.close()

    def get_attachment(self, consultation_id, attachment_id):
        if not isinstance(consultation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", consultation_id):
            raise ValueError("invalid consultation id")
        if not isinstance(attachment_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", attachment_id):
            raise ValueError("invalid attachment id")
        connection = self._connect()
        if connection is None:
            raise FileNotFoundError("consultation attachment not found")
        try:
            has_files = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='consultation_attachments'").fetchone() is not None
            row = connection.execute("SELECT id, name, mime, data FROM consultation_attachments WHERE consultation_id = ? AND id = ?",
                                     (consultation_id, attachment_id)).fetchone() if has_files else None
            if row is None:
                raise FileNotFoundError("consultation attachment not found")
            return encoded_image(row)
        finally:
            connection.close()

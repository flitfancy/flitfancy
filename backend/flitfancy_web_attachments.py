"""Private, durable attachments belonging to AstrBot web-dialogue turns."""
import base64
import hashlib
import os
import sqlite3
import uuid
from pathlib import Path

from flitfancy_model_attachments import FORMATS, fingerprint, read_attachments


def default_root():
    explicit = os.environ.get("FLITFANCY_WEB_ATTACHMENT_ROOT")
    return Path(explicit) if explicit else Path(__file__).resolve().parent / "data" / "firefly-web-attachments"


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("invalid attachment identifier") from None
    return value


class WebDialogueAttachments:
    def __init__(self, root=None):
        self.root = Path(root) if root else default_root()

    def _connect(self, create=False):
        if not create and not (self.root / "index.sqlite3").is_file():
            return None
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "files").mkdir(exist_ok=True)
        connection = sqlite3.connect(self.root / "index.sqlite3", timeout=5)
        connection.row_factory = sqlite3.Row
        if create:
            connection.execute("""CREATE TABLE IF NOT EXISTS web_attachment_requests (
                id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, fingerprint TEXT NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS web_attachments (
                id TEXT PRIMARY KEY, request_id TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL,
                size INTEGER NOT NULL, sha256 TEXT NOT NULL, filename TEXT NOT NULL
            )""")
            connection.commit()
        return connection

    def save(self, request_id, conversation_id, values, generation=None):
        request_id = _uuid(request_id)
        if not isinstance(conversation_id, str) or not conversation_id or len(conversation_id) > 128:
            raise ValueError("conversation is not ready")
        files = read_attachments(values)
        if generation is not None and generation not in ("png", "jpeg", "webp"):
            raise ValueError("invalid image generation format")
        if not files and generation is None:
            return {"created": False, "attachments": []}
        identity = fingerprint(files, generation)
        connection = self._connect(create=True)
        created = []
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT conversation_id, fingerprint FROM web_attachment_requests WHERE id = ?", (request_id,)).fetchone()
            if existing:
                if existing["conversation_id"] != conversation_id or existing["fingerprint"] != identity:
                    raise ValueError("request id already belongs to other attachments")
                connection.commit()
                return {"created": False, "attachments": self.metadata(request_id, conversation_id)}
            connection.execute("INSERT INTO web_attachment_requests(id, conversation_id, fingerprint) VALUES (?, ?, ?)",
                               (request_id, conversation_id, identity))
            for file in files:
                filename = file["id"] + "." + FORMATS[file["mime"]]
                path = self.root / "files" / filename
                with path.open("xb") as handle:
                    handle.write(file["bytes"])
                    handle.flush()
                    os.fsync(handle.fileno())
                created.append((path, file["sha256"]))
                connection.execute("INSERT INTO web_attachments(id, request_id, name, mime, size, sha256, filename) VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   (file["id"], request_id, file["name"], file["mime"], len(file["bytes"]), file["sha256"], filename))
            connection.commit()
        except BaseException:
            connection.rollback()
            for path, expected in created:
                try:
                    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
                        path.unlink()
                except OSError:
                    pass
            raise
        finally:
            connection.close()
        return {"created": True, "attachments": self.metadata(request_id, conversation_id)}

    def _rows(self, request_id, conversation_id):
        request_id = _uuid(request_id)
        if not isinstance(conversation_id, str) or not conversation_id or len(conversation_id) > 128:
            raise ValueError("invalid conversation")
        connection = self._connect()
        if connection is None:
            raise FileNotFoundError("attachments not found")
        try:
            request = connection.execute("SELECT conversation_id FROM web_attachment_requests WHERE id = ?", (request_id,)).fetchone()
            if not request or request["conversation_id"] != conversation_id:
                raise FileNotFoundError("attachments not found")
            return [dict(row) for row in connection.execute("SELECT * FROM web_attachments WHERE request_id = ? ORDER BY rowid", (request_id,)).fetchall()]
        finally:
            connection.close()

    def metadata(self, request_id, conversation_id):
        return [{name: row[name] for name in ("id", "name", "mime", "size")} for row in self._rows(request_id, conversation_id)]

    def _path(self, row):
        directory = (self.root / "files").resolve()
        path = (directory / row["filename"]).resolve()
        if path.parent != directory or not path.is_file():
            raise FileNotFoundError("attachment not found")
        return path

    def paths_for_request(self, request_id, conversation_id):
        result = []
        for row in self._rows(request_id, conversation_id):
            path = self._path(row)
            if path.stat().st_size != row["size"] or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
                raise ValueError("attachment integrity check failed")
            result.append({"id": row["id"], "name": row["name"], "mime": row["mime"], "path": str(path)})
        return result

    def get(self, request_id, attachment_id, conversation_id):
        attachment_id = _uuid(attachment_id)
        row = next((item for item in self._rows(request_id, conversation_id) if item["id"] == attachment_id), None)
        if row is None:
            raise FileNotFoundError("attachment not found")
        path = self._path(row)
        raw = path.read_bytes()
        if len(raw) != row["size"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError("attachment integrity check failed")
        return {"id": row["id"], "name": row["name"], "mime": row["mime"], "data": base64.b64encode(raw).decode("ascii")}

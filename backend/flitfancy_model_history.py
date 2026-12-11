"""Private model-chat sessions; AstrBot remains the owner of Firefly history."""
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone

from flitfancy_openai import OpenAIError, require_model_features, supports_attachments
from flitfancy_context import fit_context, shared_context
from flitfancy_model_attachments import ImageError, MAX_INPUT_BYTES, MAX_INPUT_IMAGES, encoded_image, fingerprint, read_attachments

PROFILE = re.compile(r"^[0-9a-f]{16}$")
class ModelHistoryError(Exception):
    def __init__(self, message, status=400, code="history_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def _uuid(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ModelHistoryError("会话或请求编号无效。", 400, "invalid_id") from None
    return value


def _units(text):
    try:
        return len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise ModelHistoryError("消息包含无效字符。", 400, "invalid_text") from None


def _now():
    return datetime.now(timezone.utc).isoformat()


class ModelHistoryService:
    def __init__(self, db, read_config, call_model, read_gateway=None):
        self.db = db
        self.read_config = read_config
        self.call_model = call_model
        self.read_gateway = read_gateway
        self._ready = False
        self._init_lock = threading.Lock()
        self._result_lock = threading.Lock()
        self._pending_results = {}

    def _connect(self):
        connection = self.db()
        connection.row_factory = sqlite3.Row
        return connection

    def _ensure(self):
        with self._init_lock:
            if self._ready:
                return
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("""CREATE TABLE IF NOT EXISTS model_conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, profile_id TEXT NOT NULL,
                    provider_label TEXT NOT NULL, model TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS model_conversation_turns (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                    request_id TEXT UNIQUE NOT NULL, text TEXT NOT NULL, reply TEXT NOT NULL,
                    status TEXT NOT NULL, error TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES model_conversations(id)
                )""")
                connection.execute("""CREATE TABLE IF NOT EXISTS model_conversation_attachments (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, turn_seq INTEGER NOT NULL,
                    kind TEXT NOT NULL, name TEXT NOT NULL, mime TEXT NOT NULL, data BLOB NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES model_conversations(id),
                    FOREIGN KEY(turn_seq) REFERENCES model_conversation_turns(seq)
                )""")
                # Additive migration: retain every existing session and message.
                for table, additions in (
                    ("model_conversations", (("context_floor", "INTEGER NOT NULL DEFAULT 0"), ("current_provider", "TEXT NOT NULL DEFAULT ''"), ("current_effort", "TEXT NOT NULL DEFAULT 'auto'"))),
                    ("model_conversation_turns", (("profile_id", "TEXT NOT NULL DEFAULT ''"), ("provider", "TEXT NOT NULL DEFAULT ''"),
                        ("model", "TEXT NOT NULL DEFAULT ''"), ("effort", "TEXT NOT NULL DEFAULT 'auto'"), ("context_reset", "INTEGER NOT NULL DEFAULT 0"),
                        ("attachment_fingerprint", "TEXT NOT NULL DEFAULT ''"), ("image_format", "TEXT NOT NULL DEFAULT ''"))),
                ):
                    columns = {row[1] for row in connection.execute("PRAGMA table_info(" + table + ")")}
                    for name, definition in additions:
                        if name not in columns:
                            connection.execute("ALTER TABLE " + table + " ADD COLUMN " + name + " " + definition)
                # Existing sessions were locked to one profile, so preserve their
                # original model labels when later turns use another provider.
                connection.execute("""UPDATE model_conversation_turns SET
                    profile_id = COALESCE((SELECT profile_id FROM model_conversations WHERE id=conversation_id), ''),
                    model = COALESCE((SELECT model FROM model_conversations WHERE id=conversation_id), ''),
                    provider = COALESCE((SELECT CASE provider_label
                        WHEN 'OpenAI' THEN 'openai' WHEN 'DeepSeek' THEN 'deepseek'
                        WHEN '小米 MiMo' THEN 'mimo' WHEN '自定义接口' THEN 'custom' WHEN '自定义接口 2' THEN 'custom2' WHEN '自定义接口 3' THEN 'custom3'
                        WHEN '原 Cloudflare 接口' THEN 'legacy' ELSE '' END
                        FROM model_conversations WHERE id=conversation_id), '')
                    WHERE profile_id = ''""")
                connection.execute("""UPDATE model_conversations SET current_provider = CASE provider_label
                    WHEN 'OpenAI' THEN 'openai' WHEN 'DeepSeek' THEN 'deepseek' WHEN '小米 MiMo' THEN 'mimo'
                    WHEN '自定义接口' THEN 'custom' WHEN '自定义接口 2' THEN 'custom2' WHEN '自定义接口 3' THEN 'custom3' WHEN '原 Cloudflare 接口' THEN 'legacy' ELSE '' END
                    WHERE current_provider = ''""")
                connection.execute("CREATE INDEX IF NOT EXISTS model_turns_conversation ON model_conversation_turns(conversation_id, seq)")
                connection.execute("CREATE INDEX IF NOT EXISTS model_attachments_turn ON model_conversation_attachments(conversation_id, turn_seq)")
                connection.execute("UPDATE model_conversation_turns SET status = 'interrupted', error = ?, updated_at = ? WHERE status = 'pending'",
                                   ("服务重启，本轮结果未知，请确认后再重试。", _now()))
                connection.commit()
                self._ready = True
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def create_conversation(self, conversation_id=None):
        self._ensure()
        identifier = _uuid(conversation_id) if conversation_id is not None else str(uuid.uuid4())
        stamp = _now()
        connection = self._connect()
        try:
            connection.execute("INSERT OR IGNORE INTO model_conversations(id,title,profile_id,provider_label,model,created_at,updated_at) VALUES (?, ?, '', '', '', ?, ?)",
                               (identifier, "新对话", stamp, stamp))
            connection.commit()
            return dict(connection.execute("SELECT * FROM model_conversations WHERE id = ?", (identifier,)).fetchone())
        finally:
            connection.close()

    def list_conversations(self, offset=0, limit=50):
        self._ensure()
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ModelHistoryError("历史列表参数无效。")
        connection = self._connect()
        try:
            rows = connection.execute("SELECT * FROM model_conversations ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                                      (limit + 1, offset)).fetchall()
            return {"conversations": [dict(row) for row in rows[:limit]], "has_more": len(rows) > limit,
                    "next_offset": offset + limit if len(rows) > limit else None}
        finally:
            connection.close()

    def get_conversation(self, conversation_id, before=None, limit=50):
        self._ensure()
        identifier = _uuid(conversation_id)
        if (before is not None and (type(before) is not int or before < 1)) or type(limit) is not int or not 1 <= limit <= 100:
            raise ModelHistoryError("历史消息参数无效。")
        self._retry_result(identifier)
        connection = self._connect()
        try:
            session = connection.execute("SELECT * FROM model_conversations WHERE id = ?", (identifier,)).fetchone()
            if session is None:
                raise ModelHistoryError("未找到该对话。", 404, "not_found")
            sql = "SELECT * FROM model_conversation_turns WHERE conversation_id = ?"
            args = [identifier]
            if before is not None:
                sql += " AND seq < ?"
                args.append(before)
            rows = connection.execute(sql + " ORDER BY seq DESC LIMIT ?", (*args, limit + 1)).fetchall()
            page = list(reversed(rows[:limit]))
            turns = [dict(row) for row in page]
            for turn in turns:
                attachments = connection.execute("SELECT id, kind, name, mime, length(data) AS size FROM model_conversation_attachments WHERE conversation_id = ? AND turn_seq = ? ORDER BY rowid",
                                                 (identifier, turn["seq"])).fetchall()
                turn["attachments"] = [dict(item) for item in attachments]
            return {"conversation": dict(session), "turns": turns, "has_more": len(rows) > limit,
                    "next_before": page[0]["seq"] if len(rows) > limit and page else None}
        finally:
            connection.close()

    def get_attachment(self, conversation_id, attachment_id):
        self._ensure()
        identifier, attachment_id = _uuid(conversation_id), _uuid(attachment_id)
        connection = self._connect()
        try:
            row = connection.execute("SELECT id, name, mime, data FROM model_conversation_attachments WHERE conversation_id = ? AND id = ?",
                                     (identifier, attachment_id)).fetchone()
            if row is None:
                raise ModelHistoryError("未找到该附件。", 404, "not_found")
            return encoded_image(row)
        finally:
            connection.close()

    def begin_turn(self, conversation_id, request_id, text, profile_id, *, provider=None, model=None,
                   effort=None, context_policy=None, attachments=None, image_generation=None,
                   load_gateway=None):
        self._ensure()
        identifier, request_id = _uuid(conversation_id), _uuid(request_id)
        try:
            files = read_attachments(attachments)
        except ImageError as error:
            raise ModelHistoryError(str(error), 400, "invalid_image") from None
        if image_generation is not None and (not isinstance(image_generation, dict) or image_generation.get("format") not in ("png", "jpeg", "webp")):
            raise ModelHistoryError("图片输出格式无效。", 400, "invalid_image")
        generation_format = image_generation["format"] if image_generation is not None else ""
        file_fingerprint = fingerprint(files, generation_format or None)
        if isinstance(text, str) and not text.strip() and files:
            text = "请查看附件。"
        if not isinstance(text, str) or not text.strip() or _units(text.strip()) > 4000:
            raise ModelHistoryError("消息长度需为 1–4000 字。", 400, "invalid_text")
        if not isinstance(profile_id, str) or not PROFILE.fullmatch(profile_id):
            raise ModelHistoryError("模型配置已改变，请重新选择。", 409, "profile_changed")
        if provider is not None and provider not in ("openai", "deepseek", "mimo", "custom", "custom2", "custom3"):
            raise ModelHistoryError("模型服务无效。", 400, "invalid_provider")
        if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}", model)
                or re.fullmatch(r"(?:sk-|cfat_|cfut_|ghp_)[A-Za-z0-9_-]{12,}", model, re.I)):
            raise ModelHistoryError("模型名称无效。", 400, "invalid_model")
        if effort is not None and effort not in ("auto", "none", "low", "medium", "high", "xhigh", "max"):
            raise ModelHistoryError("思考强度无效。", 400, "invalid_effort")
        if context_policy is not None and context_policy not in ("carry", "reset"):
            raise ModelHistoryError("上下文选择无效。", 400, "invalid_context_policy")
        effort = effort or "auto"
        text = text.strip()
        self._retry_result(identifier)
        connection = self._connect()

        def replay():
            existing = connection.execute("SELECT * FROM model_conversation_turns WHERE request_id = ?",
                                          (request_id,)).fetchone()
            if existing is None:
                return None
            if (existing["conversation_id"] != identifier or existing["text"] != text
                    or existing["profile_id"] != profile_id
                    or (existing["provider"] and existing["provider"] != (provider or ""))
                    or existing["effort"] != effort or existing["attachment_fingerprint"] != file_fingerprint
                    or existing["image_format"] != generation_format
                    or (context_policy is not None and bool(existing["context_reset"]) != (context_policy == "reset"))):
                raise ModelHistoryError("请求编号已用于其他消息。", 409, "request_conflict")
            return {"created": False, "turn": dict(existing)}

        try:
            existing = replay()
            if existing:
                return existing
            # No transaction or upstream dependency is needed to replay a local result.
            gateway = load_gateway() if load_gateway else {}
            require_model_features(gateway, attachments=bool(files), image_generation=image_generation is not None)
            allow_attachments = supports_attachments(gateway)
            connection.execute("BEGIN IMMEDIATE")
            existing = replay()
            if existing:
                connection.commit()
                return existing
            session = connection.execute("SELECT * FROM model_conversations WHERE id = ?", (identifier,)).fetchone()
            if session is None:
                raise ModelHistoryError("未找到该对话。", 404, "not_found")
            switched = bool(session["profile_id"] and session["profile_id"] != profile_id)
            if switched and context_policy not in ("carry", "reset"):
                raise ModelHistoryError("切换模型前请选择是否携带当前会话上下文。", 409, "context_choice_required")
            pending = connection.execute("SELECT 1 FROM model_conversation_turns WHERE conversation_id = ? AND status = 'pending' LIMIT 1",
                                         (identifier,)).fetchone()
            if pending:
                raise ModelHistoryError("请等待当前回复完成。", 409, "busy")
            floor = session["context_floor"]
            if context_policy == "reset":
                floor = connection.execute("SELECT COALESCE(MAX(seq),0) FROM model_conversation_turns WHERE conversation_id = ?", (identifier,)).fetchone()[0]
            settings = shared_context(gateway.get("shared_context"))
            rows = list(reversed(connection.execute("SELECT seq, text, reply FROM model_conversation_turns WHERE conversation_id = ? AND status = 'complete' AND seq > ? ORDER BY seq DESC LIMIT ?",
                                      (identifier, floor, settings["turns"])).fetchall()))
            groups = [[{"role": "user", "content": row["text"]}, {"role": "assistant", "content": row["reply"]}]
                      for row in rows]
            messages, selected = fit_context(groups, text, settings, include_indices=True)
            positions, cursor = [], 0
            for index, count in selected:
                positions.append((rows[index]["seq"], cursor))
                cursor += count
            slots = MAX_INPUT_IMAGES - len(files)
            remaining = MAX_INPUT_BYTES - sum(len(file["bytes"]) for file in files)
            omitted = False
            for seq, position in reversed(positions):
                past = connection.execute("SELECT id, name, mime, length(data) AS size FROM model_conversation_attachments WHERE conversation_id = ? AND turn_seq = ? AND kind = 'input' ORDER BY rowid DESC",
                                          (identifier, seq)).fetchall()
                chosen = []
                for item in past:
                    if not allow_attachments or slots <= 0 or item["size"] > remaining:
                        omitted = True
                        continue
                    data = connection.execute("SELECT id, name, mime, data FROM model_conversation_attachments WHERE conversation_id = ? AND id = ?",
                                              (identifier, item["id"])).fetchone()
                    chosen.append(encoded_image(data))
                    slots -= 1
                    remaining -= item["size"]
                if chosen:
                    messages[position]["attachments"] = list(reversed(chosen))
            if files:
                messages[-1]["attachments"] = [encoded_image({"id": file["id"], "name": file["name"], "mime": file["mime"], "data": file["bytes"]}) for file in files]
            stamp = _now()
            title = " ".join(text.split())[:40] if not session["profile_id"] else session["title"]
            connection.execute("UPDATE model_conversations SET title = ?, profile_id = ?, context_floor = ?, current_provider = ?, current_effort = ?, updated_at = ? WHERE id = ?",
                               (title, profile_id, floor, provider or session["current_provider"], effort, stamp, identifier))
            connection.execute("INSERT INTO model_conversation_turns(conversation_id, request_id, text, reply, status, error, created_at, updated_at, profile_id, provider, model, effort, context_reset, attachment_fingerprint, image_format) VALUES (?, ?, ?, '', 'pending', '', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (identifier, request_id, text, stamp, stamp, profile_id, provider or "", model or "", effort, int(context_policy == "reset"), file_fingerprint, generation_format))
            turn = dict(connection.execute("SELECT * FROM model_conversation_turns WHERE request_id = ?", (request_id,)).fetchone())
            for file in files:
                connection.execute("INSERT INTO model_conversation_attachments(id, conversation_id, turn_seq, kind, name, mime, data) VALUES (?, ?, ?, 'input', ?, ?, ?)",
                                   (file["id"], identifier, turn["seq"], file["name"], file["mime"], file["bytes"]))
            connection.commit()
            return {"created": True, "turn": turn, "messages": messages, "omitted_attachments": omitted}
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _finish(self, request_id, status, reply="", error="", model="", provider_label="", outputs=None):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            stamp = _now()
            updated = connection.execute("UPDATE model_conversation_turns SET status = ?, reply = ?, error = ?, updated_at = ? WHERE request_id = ? AND status = 'pending'",
                                         (status, reply, error[:240], stamp, request_id)).rowcount
            row = connection.execute("SELECT * FROM model_conversation_turns WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise ModelHistoryError("对话记录暂不可用。", 503, "history_unavailable")
            turn = dict(row)
            if updated and status == "complete":
                for file in outputs or []:
                    connection.execute("INSERT INTO model_conversation_attachments(id, conversation_id, turn_seq, kind, name, mime, data) VALUES (?, ?, ?, 'output', ?, ?, ?)",
                                       (file["id"], row["conversation_id"], row["seq"], file["name"], file["mime"], file["bytes"]))
                turn["model"] = str(model)[:160]
                connection.execute("UPDATE model_conversation_turns SET model = ? WHERE request_id = ?", (turn["model"], request_id))
                connection.execute("UPDATE model_conversations SET model = ?, provider_label = ?, updated_at = ? WHERE id = ?",
                                   (turn["model"], str(provider_label)[:60], stamp, row["conversation_id"]))
            elif updated:
                connection.execute("UPDATE model_conversations SET updated_at = ? WHERE id = ?", (stamp, row["conversation_id"]))
            connection.commit()
            return turn
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _save_result(self, conversation_id, request_id, status, **result):
        try:
            return self._finish(request_id, status, **result)
        except sqlite3.Error:
            with self._result_lock:
                self._pending_results[conversation_id] = (request_id, status, result)
            return None

    def _retry_result(self, conversation_id):
        with self._result_lock:
            pending = self._pending_results.get(conversation_id)
        if pending is None:
            return
        request_id, status, result = pending
        try:
            self._finish(request_id, status, **result)
        except sqlite3.Error:
            return
        with self._result_lock:
            if self._pending_results.get(conversation_id) is pending:
                del self._pending_results[conversation_id]

    def send(self, conversation_id, request_id, text, profile_id, *, provider=None, model=None,
             effort=None, context_policy=None, attachments=None, image_generation=None):
        config = None

        def load_gateway():
            nonlocal config
            config = self.read_config()
            return self.read_gateway(config, provider=provider) if self.read_gateway else {}

        begun = self.begin_turn(conversation_id, request_id, text, profile_id,
                                provider=provider, model=model, effort=effort, context_policy=context_policy,
                                attachments=attachments, image_generation=image_generation, load_gateway=load_gateway)
        if not begun["created"]:
            return {"state": begun["turn"]["status"], "turn": begun["turn"], "replayed": True}
        try:
            options = {"profile_id": profile_id}
            if provider: options["provider"] = provider
            if model: options["model"] = model
            if effort and effort != "auto": options["effort"] = effort
            if image_generation is not None: options["image_generation"] = image_generation
            result = self.call_model(begun["messages"], config, **options)
            reply = result.get("reply")
            if not isinstance(reply, str) or not reply.strip():
                raise OpenAIError("模型没有返回文字。", 502, "empty_response")
            try:
                outputs = read_attachments(result.get("generated_images"), output=True)
            except ImageError:
                raise OpenAIError("模型返回的图片格式异常。", 502, "invalid_response") from None
        except OpenAIError as error:
            self._save_result(conversation_id, request_id, "failed", error=str(error))
            raise
        except Exception:
            self._save_result(conversation_id, request_id, "failed", error="模型服务暂不可用。")
            raise ModelHistoryError("模型服务暂不可用。", 502, "model_unavailable") from None
        turn = self._save_result(conversation_id, request_id, "complete", reply=reply,
                                 model=result.get("model", ""), provider_label=result.get("provider_label", ""), outputs=outputs)
        if turn is None:
            return {"state": "unsaved", "reply": reply, "generated_images": result.get("generated_images", []),
                    "error": "答复暂未保存。请先复制答复，重新打开会话时会重试保存。"}
        response = {"state": turn["status"], "turn": turn, "replayed": False, "usage_recorded": result.get("usage_recorded", False), "omitted_attachments": begun["omitted_attachments"]}
        if outputs:
            response["generated_images"] = result.get("generated_images", [])
        return response

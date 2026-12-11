"""Read the turn records written by the local Tianxin plugin."""

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path


RECENT_LIMIT = 12
HISTORY_LIMIT = 8
TURN_FILTER = "json_extract(body, '$.kind') = 'turn.requested' AND json_extract(body, '$.source') = 'astrbot'"
PERSONA_CONTEXT = "<firefly_persona_context>"
STATE_REMINDER = "<system_reminder>\n<tianxin_current_state>"


def preview(text, limit):
    if not isinstance(text, str):
        return ""
    return text if len(text) <= limit else text[:limit] + f"\n…（仅显示前 {limit} 字）"


def text_parts(parts):
    if not isinstance(parts, list):
        return []
    return [part["text"] for part in parts
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)]


def context_history(contexts):
    if not isinstance(contexts, list):
        return [], 0
    messages = []
    for message in contexts[-HISTORY_LIMIT:]:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        text = "\n".join(text_parts(content)) if isinstance(content, list) else content
        messages.append({"role": preview(message.get("role"), 20), "text": preview(text, 1500)})
    return messages, len(contexts)


def state_view(payload):
    state = payload.get("state") or {}
    focus = state.get("current_focus") or {}
    view = {"focus": preview(focus.get("topic"), 600), "focus_status": focus.get("status")}
    for field in ("comfort", "mood", "activation"):
        value = state.get(field)
        view[field] = value if type(value) in (float, int) and math.isfinite(value) else None
    return view


def turn_view(row, events):
    request = json.loads(row["body"])["payload"]
    prompt, separator, status = (request.get("system_prompt") or "").partition(PERSONA_CONTEXT)
    parts = text_parts(request.get("extra_user_content_parts"))
    state_words = [separator + status] if separator else []
    state_words.extend(part for part in parts if part.startswith(STATE_REMINDER))
    history, history_count = context_history(request.get("contexts"))
    decision = next((e["payload"] for e in events if e["kind"] == "decision.created"), {})
    trace = [{"kind": e["kind"], "at": e["at"], "note": preview(e["payload"].get("status"), 32)}
             for e in events if e["kind"] != "decision.created"]
    trace.append({"kind": "turn.requested", "at": row["occurred_at"], "note": ""})
    if decision:
        decision_event = next(e for e in events if e["kind"] == "decision.created")
        trace.append({"kind": "decision.created", "at": decision_event["at"],
                      "note": preview((decision.get("decision") or {}).get("reason"), 500)})
    trace.sort(key=lambda item: item["at"])
    return {
        "seq": row["seq"], "at": row["occurred_at"], "model": preview(request.get("model"), 150),
        "prompt": preview(prompt.rstrip(), 24000), "state_words": preview("\n\n".join(state_words), 16000),
        "state": state_view(decision),
        "context": {"message": preview(request.get("prompt"), 3500),
                    "extra": preview("\n\n".join(part for part in parts if not part.startswith(STATE_REMINDER)), 3500),
                    "history": history, "history_count": history_count},
        "trace": trace,
    }


class TianxinTurns:
    def __init__(self, path):
        self.path = Path(path)

    def read(self, seq=None):
        if not self.path.is_file():
            return {"available": False, "recent": [], "turn": None}

        database = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(database, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            latest = db.execute(f"SELECT scope FROM events WHERE {TURN_FILTER} ORDER BY seq DESC LIMIT 1").fetchone()
            if latest is None:
                return {"available": True, "recent": [], "turn": None}

            scope = latest["scope"]
            recent = db.execute(f"SELECT seq, occurred_at AS at FROM events WHERE scope = ? AND {TURN_FILTER} "
                                "ORDER BY seq DESC LIMIT ?", (scope, RECENT_LIMIT)).fetchall()
            selected = seq if seq is not None else recent[0]["seq"]
            row = db.execute(f"SELECT * FROM events WHERE scope = ? AND seq = ? AND {TURN_FILTER}",
                             (scope, selected)).fetchone()
            if row is None:
                return {"available": True, "recent": [dict(item) for item in recent], "turn": None}

            request = json.loads(row["body"])["payload"]
            turn_id = request["turn_id"]
            related = db.execute("""
                SELECT body FROM events
                WHERE scope = ? AND (
                    event_id IN (?, ?) OR
                    (seq > ? AND json_extract(body, '$.kind') IN ('model.completed', 'output.dispatched')
                     AND json_extract(body, '$.payload.turn_id') = ?) OR
                    (json_extract(body, '$.kind') IN ('semantic.requested', 'semantic.responded', 'semantic.result')
                     AND json_extract(body, '$.payload.attempt_id') = ?
                     AND json_extract(body, '$.payload.source_event_id') = ?)
                )
                ORDER BY seq LIMIT 40
            """, (scope, request.get("source_event_id"), turn_id + ":decision", selected, turn_id,
                  request.get("semantic_attempt_id"), request.get("source_event_id"))).fetchall()
            events = [json.loads(item["body"]) for item in related]
            return {"available": True, "recent": [dict(item) for item in recent], "turn": turn_view(row, events)}

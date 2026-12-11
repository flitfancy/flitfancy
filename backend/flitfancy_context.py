"""Shared limits for private model chat and Firefly's cloud consultation."""

import json

DEFAULT_SHARED_CONTEXT = {"turns": 9, "max_units": 39000}
MAX_CONTEXT_BYTES = 50000


def shared_context(value):
    if (isinstance(value, dict) and type(value.get("turns")) is int and 0 <= value["turns"] <= 25
            and type(value.get("max_units")) is int and 4000 <= value["max_units"] <= 39000):
        return {"turns": value["turns"], "max_units": value["max_units"]}
    return dict(DEFAULT_SHARED_CONTEXT)


def units(text):
    return len(text.encode("utf-16-le")) // 2


def clip_units(text, limit):
    if units(text) <= limit:
        return text
    result, used = [], 0
    for char in text:
        width = 2 if ord(char) > 0xffff else 1
        if used + width > limit:
            break
        result.append(char)
        used += width
    return "".join(result)


def json_bytes(text):
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def fit_context(groups, current, settings=None, *, include_indices=False):
    """Fit the latest groups without splitting a turn or exceeding gateway limits.

    Groups belong to one caller's current conversation; this function never
    searches another conversation or persists its input.
    """
    policy = shared_context(settings)
    text = clip_units(current.strip(), 4000)
    used, used_bytes = units(text), json_bytes(text)
    selected = []
    candidates = list(enumerate(groups))[-policy["turns"]:] if policy["turns"] else []
    for index, group in reversed(candidates):
        clean = []
        for item in group[:2]:
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                continue
            content = item.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            limit = 4000 if item["role"] == "user" else 12000
            clean.append({"role": item["role"], "content": clip_units(content.strip(), limit)})
        size = sum(units(item["content"]) for item in clean)
        byte_size = sum(json_bytes(item["content"]) for item in clean)
        if used + size > policy["max_units"] or used_bytes + byte_size > MAX_CONTEXT_BYTES:
            break
        if clean:
            selected.append((index, clean))
            used += size
            used_bytes += byte_size
    ordered = list(reversed(selected))
    messages = [item for _, group in ordered for item in group] + [{"role": "user", "content": text}]
    return (messages, [(index, len(group)) for index, group in ordered]) if include_indices else messages

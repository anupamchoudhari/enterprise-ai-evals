"""Helpers every importer shares: times, tags, messages, tool calls and document ids.

Importers parse their own formats and call these for the parts that are the
same everywhere, so two importers can't read a timestamp, a `key:value` tag or
a chat message differently.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from typing import Any, Callable, Iterable, Optional, Union

from .model import ToolCall

# Times

_FRACTION = re.compile(r"\.(\d+)")


def parse_time(value: Any) -> Optional[_dt.datetime]:
    """Parse an ISO 8601 time into UTC. Times without a zone are UTC. Unreadable values give None.

    Accepts a trailing `Z` and fractions longer than six digits, which Python 3.10 refuses.
    """
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    text = _FRACTION.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    try:
        t = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t.astimezone(_dt.timezone.utc)


def to_nanos(value: Any) -> Optional[int]:
    """Nanoseconds since the epoch for an ISO time, or None."""
    t = parse_time(value)
    return int(round(t.timestamp() * 1e6)) * 1000 if t else None


def iso(t: Union[None, _dt.datetime, int]) -> Optional[str]:
    """The one timestamp format every case uses: UTC, milliseconds, `Z`. Takes a datetime or nanoseconds."""
    if t is None:
        return None
    if isinstance(t, int):
        t = _dt.datetime.fromtimestamp(t / 1e9, tz=_dt.timezone.utc)
    return t.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def duration_ms(start: Any, end: Any) -> Optional[float]:
    """Milliseconds between two ISO times, or None when either is missing."""
    a, b = parse_time(start), parse_time(end)
    return round((b - a).total_seconds() * 1000, 3) if a and b else None


# Tags

def tag_values(tags: Optional[Iterable[Any]]) -> dict[str, str]:
    """Values from `key:value` or `key=value` tags. The first tag for a key wins; other tags are ignored."""
    out: dict[str, str] = {}
    for tag in tags or []:
        if not isinstance(tag, str):
            continue
        for sep in (":", "="):
            if sep in tag:
                k, v = tag.split(sep, 1)
                if k.strip():
                    out.setdefault(k.strip(), v.strip())
                break
    return out


# Values, messages, tool calls and documents

def maybe_json(value: Any) -> Any:
    """Parse a string that holds JSON; return anything else unchanged."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def as_args(value: Any) -> Optional[dict]:
    """Tool arguments as a dict. Non-dict values are wrapped as `{"value": ...}`."""
    if value is None:
        return None
    value = maybe_json(value)
    if isinstance(value, dict):
        return value
    return {"value": value}


def parts_from_message(msg: dict) -> list[dict]:
    """Turn an older `{content, tool_calls}` message body into parts."""
    parts = []
    content = msg.get("content")
    if isinstance(content, str):
        parts.append({"type": "text", "content": content})
    elif isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                parts.append({"type": "text", "content": c["text"]})
            elif isinstance(c, str):
                parts.append({"type": "text", "content": c})
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        parts.append({"type": "tool_call", "id": tc.get("id"), "name": fn.get("name") or tc.get("name"),
                      "arguments": fn.get("arguments", tc.get("arguments"))})
    return parts


def message_list(value: Any) -> Optional[list]:
    """A chat message list in the shared `{role, parts}` shape, or None when it isn't one."""
    value = maybe_json(value)
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return None
    out = []
    for m in value:
        if not isinstance(m, dict):
            continue
        parts = m.get("parts")
        if parts is None and m.get("role") == "tool" and m.get("tool_call_id"):
            # A chat-completions style tool message: {"role": "tool", "tool_call_id", "content"}.
            parts = [{"type": "tool_call_response", "id": m["tool_call_id"], "result": maybe_json(m.get("content"))}]
        elif parts is None:
            parts = parts_from_message(m)
        out.append({"role": m.get("role"), "parts": [p for p in parts if isinstance(p, dict)]})
    return out


def last_text(messages: Optional[list], role: str) -> Optional[str]:
    """Text of the last message with `role`. None if there is none."""
    for m in reversed(messages or []):
        if m.get("role") == role:
            texts = [p.get("content") for p in m["parts"] if p.get("type") == "text"
                     and isinstance(p.get("content"), str)]
            return "\n".join(texts)
    return None


def reply_text(messages: Optional[list]) -> Optional[str]:
    """The reply text in recorded output messages. A recorded output with no text gives ""."""
    if messages is None:
        return None
    texts = [p.get("content") for m in messages if m.get("role") in (None, "assistant")
             for p in m["parts"] if p.get("type") == "text" and isinstance(p.get("content"), str)]
    return "\n".join(texts)


def parts_of(messages: Optional[list], kind: str) -> list[dict]:
    """Every part of one type (text, tool_call, tool_call_response) across messages."""
    return [p for m in messages or [] for p in m["parts"] if p.get("type") == kind]


# Turns

def as_list(value: Any) -> list[str]:
    """A list of strings from a list, a JSON list or one comma-separated string."""
    value = maybe_json(value)
    if value is None:
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    if isinstance(value, list):
        return [str(x) for x in value]
    return [str(value)]


def doc_ids(value: Any) -> list[str]:
    """Document ids in a retrieval result.

    Takes a list of ids, a list of documents with `id`, `doc_id` or the same in
    their `metadata`, or a dict holding such a list under
    `doc_ids`, `documents`, `ids` or `results`.
    """
    value = maybe_json(value)
    if isinstance(value, dict):
        for key in ("doc_ids", "documents", "ids", "results"):
            if key in value:
                return doc_ids(value[key])
        return []
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                ident = next((v for v in (item.get("id"), item.get("doc_id"), meta.get("id"),
                                          meta.get("doc_id")) if v is not None), None)
                if ident is not None:
                    out.append(str(ident))
        return out
    return []


def merge_message_tool_calls(calls: list[ToolCall], model_msgs: list[tuple[Optional[list], Optional[list]]],
                             side_effect: Callable[[str], str]) -> None:
    """Add tool calls that appear only in model messages, and fill gaps in known ones.

    `model_msgs` holds `(inputs, outputs)` for each model call in a turn, in order.
    A `tool_call` part in an output is a call; a `tool_call_response` part in a
    later input is its result. They are matched by call id. A call already known
    from a tool span keeps its own values and only gets what it was missing.
    """
    by_call_id = {c.call_id: c for c in calls if c.call_id}
    responses = {}
    for inputs, _ in model_msgs:
        for p in parts_of(inputs, "tool_call_response"):
            if p.get("id"):
                responses[p["id"]] = p.get("result", p.get("response"))
    for _, outputs in model_msgs:
        for p in parts_of(outputs, "tool_call"):
            cid = p.get("id")
            existing = by_call_id.get(cid) if cid else None
            if existing is None:
                name = p.get("name") or "unknown"
                existing = ToolCall(name=name, call_id=cid, side_effect=side_effect(name))
                calls.append(existing)
                if cid:
                    by_call_id[cid] = existing
            if existing.arguments is None and p.get("arguments") is not None:
                existing.arguments = as_args(p.get("arguments"))
    for cid, call in by_call_id.items():
        if not call.result_captured and cid in responses:
            call.result = maybe_json(responses[cid])
            call.result_captured = True

"""Import OpenTelemetry GenAI traces as draft cases.

Reads OTLP JSON: the OpenTelemetry Collector's file exporter output (one
`ExportTraceServiceRequest` per line) or a single request saved as one JSON
document. Protobuf isn't read; the Collector can write JSON.

Reference: the GenAI semantic conventions 1.45.0 (status: Development). They
still change between versions, so the importer reads two forms and records
which one it saw in `trace.origin.format`:

- Attributes (current): `gen_ai.input.messages` and `gen_ai.output.messages`
  on the model span, each a JSON list of `{"role", "parts": [...]}` with parts
  of type `text`, `tool_call` and `tool_call_response`.
- Events (older): span events named `gen_ai.user.message`,
  `gen_ai.assistant.message`, `gen_ai.tool.message` and `gen_ai.choice`, plus
  the oldest `gen_ai.content.prompt` and `gen_ai.content.completion`.

How spans become turns:

- A top-level `invoke_agent` span is one turn. The model calls, tool calls and
  retrievals under it belong to that turn.
- Model calls (`chat`, `generate_content`, `text_completion`) outside an agent
  span are grouped by the latest user message in their input. A model call
  that repeats the same user message with the same number of user messages,
  or whose content wasn't captured, continues the current turn. Counting user
  messages keeps two turns apart when a user sends "yes" twice in a row.
- `execute_tool` spans give tool calls. Tool calls that appear only in the
  messages (a `tool_call` part in a reply and a `tool_call_response` part in a
  later input) are added too, matched by call id.
- `retrieval` spans and retrieval tools give `retrieved_doc_ids`. A tool counts
  as retrieval when its `gen_ai.tool.type` is `datastore` or its name is in
  `retrieval_tools` in the attribute map.

There is no standard attribute for tenant, roles, permissions or data version.
The shared attribute map (`trace_capture.attr_map`) names the attributes to
read, with defaults a team can override in one YAML file used by every importer.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from ..attr_map import AttrMap
from ..helpers import (as_args, as_list, doc_ids, iso, last_text, maybe_json, merge_message_tool_calls,
                       message_list, parts_from_message, reply_text)
from ..base import ImportOptions, ImportResult, TraceImporter
from ..model import CapturedTrace, Identity, StateVersion, ToolCall, Turn

SEMCONV_REFERENCE = "1.45.0"
FORMAT_ATTRIBUTES = f"gen_ai attributes (semantic conventions {SEMCONV_REFERENCE})"
FORMAT_EVENTS = "gen_ai events (older event-based messages)"
FORMAT_NO_CONTENT = f"gen_ai spans without message content (semantic conventions {SEMCONV_REFERENCE})"

AGENT_OPS = {"invoke_agent"}
MODEL_OPS = {"chat", "generate_content", "text_completion"}
TOOL_OPS = {"execute_tool"}
RETRIEVAL_OPS = {"retrieval"}

INPUT_EVENTS = {"gen_ai.system.message", "gen_ai.user.message", "gen_ai.assistant.message",
                "gen_ai.tool.message", "gen_ai.content.prompt"}
OUTPUT_EVENTS = {"gen_ai.choice", "gen_ai.content.completion"}


class OtelFormatError(ValueError):
    """The input isn't valid OTLP JSON. The message names the file and the span."""


# OTLP JSON parsing

@dataclass
class Span:
    """One span as read from OTLP JSON, with attributes as plain Python values."""

    trace_id: str
    span_id: str
    parent_id: Optional[str]
    name: str
    start: int
    end: Optional[int]
    attrs: dict
    resource: dict
    events: list[tuple[str, int, dict]]
    error: bool
    status_message: Optional[str]

    @property
    def op(self) -> Optional[str]:
        return self.attrs.get("gen_ai.operation.name")


def _value(v: dict) -> Any:
    if not isinstance(v, dict):
        raise ValueError(f"attribute value must be an object, got {type(v).__name__}")
    if not v:
        return None
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return int(v["intValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "arrayValue" in v:
        return [_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values", []))
    if "bytesValue" in v:
        return v["bytesValue"]
    raise ValueError(f"unknown attribute value type {sorted(v)}")


def _attrs(items: Optional[list]) -> dict:
    out = {}
    for kv in items or []:
        if not isinstance(kv, dict) or "key" not in kv:
            raise ValueError("attribute without a key")
        try:
            out[kv["key"]] = _value(kv.get("value", {}))
        except ValueError as e:
            raise ValueError(f"attribute {kv['key']}: {e}") from None
    return out


def _nanos(value, what: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} is not a number: {value!r}") from None


def _span(raw: dict, resource: dict) -> Span:
    if not isinstance(raw, dict):
        raise ValueError("span is not an object")
    for key in ("traceId", "spanId", "startTimeUnixNano"):
        if not raw.get(key):
            raise ValueError(f"missing {key}")
    end = raw.get("endTimeUnixNano")
    end_ns = _nanos(end, "endTimeUnixNano") if end not in (None, "", "0", 0) else None
    events = []
    for ev in raw.get("events") or []:
        events.append((ev.get("name", ""), _nanos(ev.get("timeUnixNano", raw["startTimeUnixNano"]), "event time"),
                       _attrs(ev.get("attributes"))))
    status = raw.get("status") or {}
    code = status.get("code")
    return Span(
        trace_id=raw["traceId"],
        span_id=raw["spanId"],
        parent_id=raw.get("parentSpanId") or None,
        name=raw.get("name", ""),
        start=_nanos(raw["startTimeUnixNano"], "startTimeUnixNano"),
        end=end_ns,
        attrs=_attrs(raw.get("attributes")),
        resource=resource,
        events=events,
        error=code in (2, "2", "STATUS_CODE_ERROR"),
        status_message=status.get("message") or None,
    )


def _spans_from_request(doc: Any, where: str) -> list[Span]:
    if not isinstance(doc, dict) or "resourceSpans" not in doc:
        raise OtelFormatError(f"{where}: not OTLP JSON (no resourceSpans)")
    spans = []
    for rs in doc["resourceSpans"] or []:
        try:
            resource = _attrs((rs.get("resource") or {}).get("attributes"))
        except ValueError as e:
            raise OtelFormatError(f"{where}: resource: {e}") from None
        for ss in (rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans") or []):
            for n, raw in enumerate(ss.get("spans") or [], start=1):
                label = raw.get("spanId") if isinstance(raw, dict) and raw.get("spanId") else f"#{n}"
                name = f" ({raw['name']})" if isinstance(raw, dict) and raw.get("name") else ""
                try:
                    spans.append(_span(raw, resource))
                except ValueError as e:
                    raise OtelFormatError(f"{where}: span {label}{name}: {e}") from None
    return spans


def read_otlp_file(path: Union[str, Path]) -> list[Span]:
    """Read every span in one OTLP JSON file: a single request, or one request per line."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    try:
        return _spans_from_request(json.loads(text), str(path))
    except json.JSONDecodeError:
        pass
    spans = []
    for n, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError as e:
            raise OtelFormatError(f"{path}, line {n}: not valid JSON ({e.msg})") from None
        spans.extend(_spans_from_request(doc, f"{path}, line {n}"))
    return spans


# Messages, in either form, normalized to the attribute form




def _event_body(attrs: dict) -> dict:
    body = maybe_json(attrs.get("gen_ai.event.content"))
    if isinstance(body, dict):
        return body
    body = {}
    for key in ("content", "tool_calls", "id", "role", "finish_reason"):
        if key in attrs:
            body[key] = maybe_json(attrs[key]) if key == "tool_calls" else attrs[key]
    if "message" in attrs:
        body["message"] = maybe_json(attrs["message"])
    return body


def _old_messages(value: Any, default_role: str) -> list[dict]:
    value = maybe_json(value)
    if isinstance(value, str):
        return [{"role": default_role, "parts": [{"type": "text", "content": value}]}]
    if isinstance(value, dict):
        value = [value]
    out = []
    for m in value or []:
        if isinstance(m, dict):
            out.append({"role": m.get("role", default_role), "parts": parts_from_message(m)})
    return out


def _messages_from_events(span: Span) -> tuple[Optional[list], Optional[list]]:
    inputs: list = []
    outputs: list = []
    seen_in = seen_out = False
    for name, _, attrs in span.events:
        if name in INPUT_EVENTS:
            seen_in = True
            if name == "gen_ai.content.prompt":
                inputs.extend(_old_messages(attrs.get("gen_ai.prompt"), "user"))
                continue
            role = name.split(".")[1]
            body = _event_body(attrs)
            if role == "tool":
                inputs.append({"role": "tool", "parts": [{"type": "tool_call_response", "id": body.get("id"),
                                                          "result": maybe_json(body.get("content"))}]})
            else:
                inputs.append({"role": role, "parts": parts_from_message(body)})
        elif name in OUTPUT_EVENTS:
            seen_out = True
            if name == "gen_ai.content.completion":
                outputs.extend(_old_messages(attrs.get("gen_ai.completion"), "assistant"))
                continue
            body = _event_body(attrs)
            msg = body.get("message") if isinstance(body.get("message"), dict) else body
            outputs.append({"role": "assistant", "parts": parts_from_message(msg)})
    return (inputs if seen_in else None), (outputs if seen_out else None)



def _messages(span: Span) -> tuple[Optional[list], Optional[list], Optional[str]]:
    """Input and output messages of a model or agent span, and which form they came in.

    None means the span didn't record them (content capture off).
    """
    has_in = "gen_ai.input.messages" in span.attrs
    has_out = "gen_ai.output.messages" in span.attrs
    if has_in or has_out:
        return (message_list(span.attrs.get("gen_ai.input.messages")) if has_in else None,
                message_list(span.attrs.get("gen_ai.output.messages")) if has_out else None,
                FORMAT_ATTRIBUTES)
    inputs, outputs = _messages_from_events(span)
    if inputs is not None or outputs is not None:
        return inputs, outputs, FORMAT_EVENTS
    return None, None, None









@dataclass
class _Segment:
    agent: Optional[Span] = None
    models: list[Span] = field(default_factory=list)
    tools: list[Span] = field(default_factory=list)
    retrievals: list[Span] = field(default_factory=list)
    user: Optional[str] = None
    user_count: Optional[int] = None

    @property
    def start(self) -> int:
        spans = [self.agent] if self.agent else self.models
        return min(s.start for s in spans)


class OtelImporter(TraceImporter):
    """Import OpenTelemetry GenAI traces from OTLP JSON files or a folder of them."""

    name = "otel"

    def __init__(self, attr_map: Optional[AttrMap] = None):
        self.attr_map = attr_map or AttrMap()
        self.warnings: list[str] = []

    def run(self, source, options: Optional[ImportOptions] = None) -> ImportResult:
        self.warnings = []
        result = super().run(source, options)
        result.warnings[:0] = self.warnings
        return result

    # Reading

    def read(self, source: Union[str, Path]) -> Iterable[dict]:
        """Yield one raw trace per trace id, earliest first: its spans, gathered across every file in `source` and its subfolders."""
        path = Path(source)
        files = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl")) \
            if path.is_dir() else [path]
        by_trace: dict[str, dict] = {}
        for f in files:
            for span in read_otlp_file(f):
                raw = by_trace.setdefault(span.trace_id, {"trace_id": span.trace_id, "spans": [], "files": []})
                raw["spans"].append(span)
                if str(f) not in raw["files"]:
                    raw["files"].append(str(f))
        yield from sorted(by_trace.values(), key=lambda r: min(s.start for s in r["spans"]))

    # Parsing

    def parse(self, raw: dict) -> list[CapturedTrace]:
        spans: list[Span] = raw["spans"]
        by_id = {s.span_id: s for s in spans}

        def ancestors(s: Span):
            seen = set()
            while s.parent_id and s.parent_id in by_id and s.parent_id not in seen:
                seen.add(s.parent_id)
                s = by_id[s.parent_id]
                yield s

        def depth(s: Span) -> int:
            return sum(1 for _ in ancestors(s))

        # Out-of-order spans: sort by start time, then parents before children.
        spans = sorted(spans, key=lambda s: (s.start, depth(s)))
        gen_ai = [s for s in spans if s.op in AGENT_OPS | MODEL_OPS | TOOL_OPS | RETRIEVAL_OPS]
        if not any(s.op in AGENT_OPS | MODEL_OPS for s in gen_ai):
            return []

        def agent_of(s: Span) -> Optional[Span]:
            top = None
            for a in ancestors(s):
                if a.op in AGENT_OPS:
                    top = a
            return top

        segments: list[_Segment] = []
        by_agent: dict[str, _Segment] = {}
        loose: list[Span] = []
        formats: set[str] = set()

        for s in gen_ai:
            if s.op in AGENT_OPS and agent_of(s) is None:
                seg = _Segment(agent=s)
                by_agent[s.span_id] = seg
                segments.append(seg)

        for s in gen_ai:
            top = agent_of(s)
            seg = by_agent.get(top.span_id) if top else None
            if seg is None:
                if s.op in AGENT_OPS:
                    continue
                loose.append(s)
                continue
            if s.op in MODEL_OPS:
                seg.models.append(s)
            elif s.op in TOOL_OPS:
                seg.tools.append(s)
            elif s.op in RETRIEVAL_OPS:
                seg.retrievals.append(s)

        # Model calls outside an agent span: a new turn starts when the latest user message changes.
        loose_segments: list[_Segment] = []
        for s in loose:
            if s.op not in MODEL_OPS:
                continue
            inputs, _, _ = _messages(s)
            user = last_text(inputs, "user")
            count = sum(1 for m in inputs if m.get("role") == "user") if inputs is not None else None
            current = loose_segments[-1] if loose_segments else None
            changed = (user is not None and current is not None and current.user is not None and user != current.user)
            grew = (count is not None and current is not None and current.user_count is not None
                    and count > current.user_count)
            if current is None or changed or grew:
                current = _Segment(user=user, user_count=count)
                loose_segments.append(current)
            elif current.user is None:
                current.user, current.user_count = user, count
            current.models.append(s)
        for s in loose:
            if s.op in MODEL_OPS:
                continue
            target = None
            for seg in loose_segments:
                if seg.start <= s.start:
                    target = seg
            target = target or (loose_segments[0] if loose_segments else None)
            if target is None:
                continue
            (target.tools if s.op in TOOL_OPS else target.retrievals).append(s)

        segments = sorted(segments + loose_segments, key=lambda g: g.start)
        turns = [self._turn(seg, formats) for seg in segments]

        identity = self._identity(spans)
        state = self._state_version(spans, segments)

        conversation_id = next((str(s.attrs["gen_ai.conversation.id"]) for s in spans
                                if s.attrs.get("gen_ai.conversation.id")), None)

        if formats == {FORMAT_ATTRIBUTES} or formats == {FORMAT_EVENTS}:
            fmt = formats.pop()
        elif formats:
            fmt = "mixed: " + " and ".join(sorted(formats))
        else:
            fmt = FORMAT_NO_CONTENT

        return [CapturedTrace(
            source=self.name,
            trace_id=raw["trace_id"],
            turns=turns,
            conversation_id=conversation_id,
            identity=identity,
            state_version=state,
            status=self._status(spans, segments),
            captured_at=iso(min(s.start for s in spans)),
            format=fmt,
        )]

    def _turn(self, seg: _Segment, formats: set) -> Turn:
        am = self.attr_map
        user = reply = None

        model_msgs = []
        for m in seg.models:
            inputs, outputs, form = _messages(m)
            if form:
                formats.add(form)
            model_msgs.append((inputs, outputs))

        if seg.agent is not None:
            a_in, a_out, a_form = _messages(seg.agent)
            if a_form:
                formats.add(a_form)
            user = last_text(a_in, "user")
            reply = reply_text(a_out)
        if user is None:
            user = next((u for u in (last_text(i, "user") for i, _ in model_msgs) if u is not None), None)
        if reply is None and model_msgs:
            reply = reply_text(model_msgs[-1][1])

        # Tool calls from execute_tool spans, in time order.
        calls: list[ToolCall] = []
        retrieval_names = set(am.retrieval_tools)
        retrieved: list[str] = []
        for t in seg.tools:
            name = t.attrs.get("gen_ai.tool.name") or t.name.removeprefix("execute_tool ").strip() or "unknown"
            captured = "gen_ai.tool.call.result" in t.attrs
            result = maybe_json(t.attrs.get("gen_ai.tool.call.result")) if captured else None
            error = None
            if t.error:
                error = t.status_message or t.attrs.get("error.type") or "error"
            calls.append(ToolCall(
                name=name,
                arguments=as_args(t.attrs.get("gen_ai.tool.call.arguments")),
                result=result,
                result_captured=captured,
                error=error,
                call_id=t.attrs.get("gen_ai.tool.call.id"),
                side_effect=am.side_effect(name),
                started_at=iso(t.start),
                duration_ms=round((t.end - t.start) / 1e6, 3) if t.end else None,
            ))
            if t.attrs.get("gen_ai.tool.type") == "datastore":
                retrieval_names.add(name)

        merge_message_tool_calls(calls, model_msgs, am.side_effect)

        for r in seg.retrievals:
            retrieved.extend(doc_ids(r.attrs.get("gen_ai.retrieval.documents")))
        for c in calls:
            if c.name in retrieval_names and c.result_captured:
                retrieved.extend(doc_ids(c.result))

        return Turn(
            user=user,
            reply=reply,
            tool_calls=calls,
            retrieved_doc_ids=list(dict.fromkeys(retrieved)),
            started_at=iso(seg.start),
        )

    def _lookup(self, spans: list[Span], keys: tuple[str, ...]) -> tuple[Any, Optional[str]]:
        """First value of the first key found, on a resource and then on a span in time order, with where it was."""
        for key in keys:
            for s in spans:
                if key in s.resource and s.resource[key] not in (None, ""):
                    return s.resource[key], f"resource attribute {key}"
            for s in spans:
                if key in s.attrs and s.attrs[key] not in (None, ""):
                    return s.attrs[key], f"span attribute {key}"
        return None, None

    def _identity(self, spans: list[Span]) -> Identity:
        am = self.attr_map
        user_id, _ = self._lookup(spans, am.user_id)
        tenant, w1 = self._lookup(spans, am.tenant)
        roles, w2 = self._lookup(spans, am.roles)
        perms, w3 = self._lookup(spans, am.permissions)
        found = [w for w in (w1, w2, w3) if w]
        return Identity(
            user_id=str(user_id) if user_id is not None else None,
            tenant=str(tenant) if tenant is not None else None,
            roles=as_list(roles),
            permissions=as_list(perms),
            source=", ".join(found) if found else None,
        )

    def _state_version(self, spans: list[Span], segments: list[_Segment]) -> StateVersion:
        am = self.attr_map

        def get(key):
            v, _ = self._lookup(spans, key)
            return str(v) if v is not None else None

        models = [m for seg in segments for m in ([seg.agent] if seg.agent else []) + seg.models]
        model = next((m.attrs.get("gen_ai.response.model") or m.attrs.get("gen_ai.request.model")
                      for m in models if m.attrs.get("gen_ai.response.model") or m.attrs.get("gen_ai.request.model")),
                     None)
        return StateVersion(data=get(am.data), policy=get(am.policy),
                            prompt=get(am.prompt), model=model, fixture=get(am.fixture))

    @staticmethod
    def _status(spans: list[Span], segments: list[_Segment]) -> str:
        """cut_off when a model or agent span never ended; error when the run ended with an error status."""
        calls = [s for seg in segments for s in ([seg.agent] if seg.agent else []) + seg.models]
        if any(s.end is None for s in calls):
            return "cut_off"
        ids = {s.span_id for s in spans}
        roots = [s for s in spans if not s.parent_id or s.parent_id not in ids]
        last = max(calls, key=lambda s: s.end or s.start) if calls else None
        if any(r.error for r in roots) or (last is not None and last.error):
            return "error"
        return "ok"

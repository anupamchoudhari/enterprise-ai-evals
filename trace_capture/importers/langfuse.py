"""Import Langfuse traces as draft cases.

Two ways in:

- **Export files.** JSON or JSONL holding traces with their `observations`
  (the shape the UI export and the older trace API give), API list responses
  (`{"data": [...]}`), or observation rows from the public API v2, which carry
  `traceId` and are grouped back into traces here. A folder is read with its subfolders.
- **API pull.** `fetch_observations` reads one trace or one session through
  `GET /api/public/v2/observations`, using `LANGFUSE_PUBLIC_KEY`,
  `LANGFUSE_SECRET_KEY` and `LANGFUSE_HOST`. It uses only the standard
  library. Keys go in the request header and nowhere else. Self-hosted
  Langfuse without the v2 API can export files instead.

How a trace becomes a turn:

- Each trace is one turn, and `sessionId` joins traces into a conversation.
- The user message comes from the trace input, else the root observation's
  input, else the first generation's last user message. The reply comes from
  the trace output, else the root observation's output, else the last
  generation's output. Inputs and outputs may be plain text, a chat message
  list, or a dict such as `{"question": ...}`.
- Tool calls come from `TOOL` observations, from `SPAN` observations named in
  the attribute map's tool lists, and from tool calls that appear only in
  generation messages, matched by call id.
- `RETRIEVER` observations and retrieval tools give `retrieved_doc_ids`.
- Identity and versions come from the trace's `userId`, then trace metadata
  and `key:value` tags, through the shared attribute map. When nothing names
  the prompt version, a generation's `promptName` and `promptVersion` do.

Langfuse can also receive OpenTelemetry spans. When an observation's metadata
carries `gen_ai.*` attributes, the trace goes through the OpenTelemetry
importer's mapping. Langfuse also copies message content and tool arguments
and results onto each observation's `input` and `output`, so those fill
whatever the span attributes left out, along with the prompt version and model.

An input or output in a shape with no clear text, such as `{"system": ...,
"ctx": ...}`, is left out with a warning. The JSON is never used as the
user's message or the reply.
"""
from __future__ import annotations

import base64
import datetime as _dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Union

from ..attr_map import AttrMap
from ..base import ImportOptions, ImportResult, TraceImporter
from ..model import CapturedTrace, Identity, StateVersion, ToolCall, Turn
from ..helpers import (as_args, as_list, doc_ids, duration_ms, last_text, maybe_json, merge_message_tool_calls,
                       message_list, reply_text, tag_values, to_nanos)
from .otel import OtelImporter, Span

FORMAT_EXPORT = "langfuse traces with observations"
FORMAT_ROWS = "langfuse observation rows (public API v2)"
OTEL_SUFFIX = ", via Langfuse"

PUBLIC_KEY_ENV = "LANGFUSE_PUBLIC_KEY"
SECRET_KEY_ENV = "LANGFUSE_SECRET_KEY"
HOST_ENV = "LANGFUSE_HOST"
DEFAULT_HOST = "https://cloud.langfuse.com"
API_FIELDS = "core,basic,io,metadata,model,trace_context"

USER_KEYS = ("input", "question", "query", "user_input", "message", "prompt", "text", "content")
REPLY_KEYS = ("output", "answer", "response", "result", "completion", "content", "text")


class LangfuseFormatError(ValueError):
    """The input isn't a Langfuse export. The message names the file and the item."""


class LangfuseAPIError(RuntimeError):
    """The Langfuse API refused or failed a request. The message never holds the keys."""


# Reading text out of inputs and outputs

UNREADABLE = object()  # an input or output was recorded, in a shape the importer can't read text from

def _chat(value: Any) -> Optional[list]:
    """A chat message list, if `value` is one (or a dict holding one under `messages`)."""
    value = maybe_json(value)
    if isinstance(value, dict) and isinstance(value.get("messages"), list):
        value = value["messages"]
    if isinstance(value, dict) and "role" in value:
        value = [value]
    if isinstance(value, list) and value and all(isinstance(m, dict) and "role" in m for m in value):
        return message_list(value)
    return None


def _only_string(value: dict):
    """The one string value of a dict that holds exactly one, else UNREADABLE."""
    strings = [v for v in value.values() if isinstance(v, str)]
    return strings[0] if len(value) == 1 and len(strings) == 1 else UNREADABLE


def _user_text(value: Any):
    """The user's message in a trace or observation input.

    None if nothing was recorded. UNREADABLE when something was recorded in a
    shape with no clear user message, such as `{"system": ..., "ctx": ...}`.
    The JSON itself is never used as the message, because it isn't what the user said.
    """
    value = maybe_json(value)
    if value is None:
        return None
    if isinstance(value, str):
        return value
    msgs = _chat(value)
    if msgs is not None:
        return last_text(msgs, "user")
    if isinstance(value, dict):
        for key in USER_KEYS:
            if key in value and value[key] is not None:
                return _user_text(value[key])
        return _only_string(value)
    return UNREADABLE


def _reply_text(value: Any):
    """The reply in a trace, observation or generation output.

    None if nothing was recorded, UNREADABLE when the output has no clear reply text.
    """
    value = maybe_json(value)
    if value is None:
        return None
    if isinstance(value, str):
        return value
    msgs = _chat(value)
    if msgs is not None:
        own = [m for m in msgs if m.get("role") == "assistant"]
        return reply_text(own[-1:] if own else msgs)
    if isinstance(value, dict):
        for key in REPLY_KEYS:
            if key in value and value[key] is not None:
                return _reply_text(value[key])
        return _only_string(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return UNREADABLE


# Reading files

def _is_trace(d: dict) -> bool:
    return "id" in d and "type" not in d and ("observations" in d or "timestamp" in d or "sessionId" in d)


def _is_row(d: dict) -> bool:
    return "traceId" in d and "type" in d


def _collect(doc: Any, where: str, traces: dict, rows: list) -> None:
    if isinstance(doc, list):
        for n, item in enumerate(doc, start=1):
            _collect(item, f"{where}, item {n}", traces, rows)
        return
    if not isinstance(doc, dict):
        raise LangfuseFormatError(f"{where}: expected a trace or an observation, got {type(doc).__name__}")
    if isinstance(doc.get("data"), list) and "id" not in doc:
        _collect(doc["data"], where, traces, rows)
        return
    if _is_row(doc):
        rows.append(doc)
        return
    if _is_trace(doc):
        obs = doc.get("observations") or []
        if not isinstance(obs, list):
            raise LangfuseFormatError(f"{where}: trace {doc['id']}: observations must be a list")
        for n, o in enumerate(obs, start=1):
            if not isinstance(o, dict) or not o.get("id"):
                raise LangfuseFormatError(f"{where}: trace {doc['id']}: observation {n} has no id")
        entry = traces.setdefault(str(doc["id"]), {"trace": {}, "observations": [], "format": FORMAT_EXPORT})
        entry["trace"].update({k: v for k, v in doc.items() if k != "observations"})
        entry["observations"].extend(obs)
        return
    raise LangfuseFormatError(f"{where}: not a Langfuse trace or observation (no id with observations, "
                              f"and no traceId with type)")


def group_rows(rows: list[dict], traces: Optional[dict] = None) -> dict:
    """Group observation rows into raw traces by `traceId`. Trace-level fields come from the rows."""
    traces = traces if traces is not None else {}
    for r in rows:
        tid = str(r["traceId"])
        entry = traces.setdefault(tid, {"trace": {"id": tid}, "observations": [], "format": FORMAT_ROWS})
        t = entry["trace"]
        for src, dst in (("sessionId", "sessionId"), ("userId", "userId"), ("traceName", "name"),
                         ("tags", "tags"), ("release", "release")):
            if r.get(src) is not None and t.get(dst) is None:
                t[dst] = r[src]
        start = r.get("startTime")
        if start and (t.get("timestamp") is None or (to_nanos(start) or 0) < (to_nanos(t["timestamp"]) or 0)):
            t["timestamp"] = start
        entry["observations"].append(r)
    return traces


def read_export(path: Union[str, Path]) -> dict:
    """Read one export file into raw traces keyed by trace id."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    traces: dict = {}
    rows: list = []
    try:
        _collect(json.loads(text), str(path), traces, rows)
    except json.JSONDecodeError:
        for n, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                doc = json.loads(line)
            except json.JSONDecodeError as e:
                raise LangfuseFormatError(f"{path}, line {n}: not valid JSON ({e.msg})") from None
            _collect(doc, f"{path}, line {n}", traces, rows)
    return group_rows(rows, traces)


# The API pull

def fetch_observations(trace_id: Optional[str] = None, session_id: Optional[str] = None, *,
                       host: Optional[str] = None, public_key: Optional[str] = None,
                       secret_key: Optional[str] = None, from_time: Optional[str] = None,
                       to_time: Optional[str] = None, opener: Optional[Callable] = None,
                       limit: int = 1000, max_pages: int = 100) -> list[dict]:
    """Read every observation of one trace or one session from the public API v2.

    Keys come from the arguments or from LANGFUSE_PUBLIC_KEY and
    LANGFUSE_SECRET_KEY, and a missing key is an error before any request.
    The time window defaults to the last 90 days, because the API asks for a
    bounded window. Cursors are followed to the end of the one trace or session.
    """
    if (trace_id is None) == (session_id is None):
        raise ValueError("Give exactly one of trace_id or session_id.")
    public_key = public_key or os.environ.get(PUBLIC_KEY_ENV)
    secret_key = secret_key or os.environ.get(SECRET_KEY_ENV)
    missing = [name for name, v in ((PUBLIC_KEY_ENV, public_key), (SECRET_KEY_ENV, secret_key)) if not v]
    if missing:
        raise LangfuseAPIError(f"Set {' and '.join(missing)} to pull from the Langfuse API.")
    host = (host or os.environ.get(HOST_ENV) or DEFAULT_HOST).rstrip("/")
    opener = opener or urllib.request.urlopen

    now = _dt.datetime.now(_dt.timezone.utc)
    to_time = to_time or now.strftime("%Y-%m-%dT%H:%M:%SZ")
    from_time = from_time or (now - _dt.timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = {"fields": API_FIELDS, "limit": str(limit), "fromStartTime": from_time, "toStartTime": to_time}
    if trace_id is not None:
        params["traceId"] = trace_id
    else:
        params["filter"] = json.dumps([{"type": "string", "column": "sessionId", "operator": "=",
                                        "value": session_id}])
    auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()

    rows: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        query = dict(params, **({"cursor": cursor} if cursor else {}))
        url = f"{host}/api/public/v2/observations?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
        try:
            with opener(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            hint = " Check the keys and LANGFUSE_HOST." if e.code in (401, 403) else ""
            raise LangfuseAPIError(f"Langfuse API answered {e.code} for {host}.{hint}") from None
        except urllib.error.URLError as e:
            raise LangfuseAPIError(f"Couldn't reach {host}: {e.reason}") from None
        page = body.get("data") or []
        for r in page:
            if session_id is not None and r.get("sessionId") is None:
                r["sessionId"] = session_id
        rows.extend(page)
        cursor = (body.get("meta") or {}).get("cursor")
        if not cursor:
            if not rows:
                what = f"trace {trace_id}" if trace_id is not None else f"session {session_id}"
                raise LangfuseAPIError(
                    f"Langfuse returned no observations for {what} between {from_time} and {to_time}. "
                    f"Check the id, or pass from_time if it is older.")
            return rows
    raise LangfuseAPIError(f"Stopped after {max_pages} pages; narrow the time window.")


# The importer

def _prompt_and_model(gens: list[dict]) -> tuple[Optional[str], Optional[str]]:
    """The prompt version from Langfuse prompt management, and the first model named, from generations."""
    prompt = None
    g = next((g for g in gens if g.get("promptName")), None)
    if g is not None:
        version = g.get("promptVersion")
        prompt = f"{g['promptName']} v{version}" if version is not None else str(g["promptName"])
    model = next((g.get("model") for g in gens if g.get("model")), None)
    return prompt, model


def _has_gen_ai(obs: list[dict]) -> bool:
    for o in obs:
        meta = o.get("metadata") if isinstance(o.get("metadata"), dict) else {}
        attrs = meta.get("attributes") if isinstance(meta.get("attributes"), dict) else meta
        if any(str(k).startswith("gen_ai.") for k in attrs):
            return True
    return False


class LangfuseImporter(TraceImporter):
    """Import Langfuse traces from export files, a folder of them, or the API."""

    name = "langfuse"

    def __init__(self, attr_map: Optional[AttrMap] = None, host: Optional[str] = None):
        self.attr_map = attr_map or AttrMap()
        self.host = (host or os.environ.get(HOST_ENV) or "").rstrip("/") or None
        self.warnings: list[str] = []

    def run(self, source, options: Optional[ImportOptions] = None) -> ImportResult:
        self.warnings = []
        result = super().run(source, options)
        result.warnings[:0] = self.warnings
        return result

    def _read(self, fn, value: Any, trace_id: str, what: str) -> Optional[str]:
        """Read text with `fn`. A shape with no clear text gives None and a warning."""
        text = fn(value)
        if text is UNREADABLE:
            value = maybe_json(value)
            shape = f"keys {sorted(value)[:6]}" if isinstance(value, dict) else type(value).__name__
            self.warnings.append(f"Trace {trace_id}: the {what} has no clear text ({shape}), so it was left out.")
            return None
        return text

    def read(self, source: Union[str, Path]) -> Iterable[dict]:
        """Yield one raw trace per trace id, earliest first, gathered across every file in `source` and its subfolders."""
        path = Path(source)
        files = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl")) \
            if path.is_dir() else [path]
        traces: dict = {}
        for f in files:
            for tid, entry in read_export(f).items():
                known = traces.setdefault(tid, {"trace": {}, "observations": [], "format": entry["format"]})
                known["trace"].update({k: v for k, v in entry["trace"].items() if v is not None})
                known["observations"].extend(entry["observations"])
        yield from sorted(traces.values(), key=lambda e: to_nanos(e["trace"].get("timestamp")) or 0)

    def pull(self, trace_id: Optional[str] = None, session_id: Optional[str] = None,
             options: Optional[ImportOptions] = None, **fetch_kwargs) -> ImportResult:
        """Import one trace or one session straight from the API."""
        fetch_kwargs.setdefault("host", self.host)
        rows = fetch_observations(trace_id, session_id, **fetch_kwargs)
        raws = sorted(group_rows(rows).values(), key=lambda e: to_nanos(e["trace"].get("timestamp")) or 0)
        self.warnings = []
        result = ImportResult(traces_read=len(raws))
        captured = [c for raw in raws for c in self.parse(raw)]
        result = self.convert_all(captured, options or ImportOptions(), result)
        result.warnings[:0] = self.warnings
        return result

    # Parsing

    def parse(self, raw: dict) -> list[CapturedTrace]:
        trace, obs = raw["trace"], list(raw["observations"])
        if _has_gen_ai(obs):
            via_otel = self._parse_otel(trace, obs)
            if via_otel:
                return via_otel
        return [self._parse_native(trace, obs, raw.get("format") or FORMAT_EXPORT)]

    def _url(self, trace: dict) -> Optional[str]:
        if trace.get("htmlPath") and self.host:
            return self.host + trace["htmlPath"]
        return None

    def _sorted(self, obs: list[dict]) -> list[dict]:
        by_id = {o["id"]: o for o in obs}

        def depth(o):
            n, seen = 0, set()
            while o.get("parentObservationId") in by_id and o["parentObservationId"] not in seen:
                seen.add(o["parentObservationId"])
                o = by_id[o["parentObservationId"]]
                n += 1
            return n

        return sorted(obs, key=lambda o: (to_nanos(o.get("startTime")) or 0, depth(o)))

    def _parse_native(self, trace: dict, obs: list[dict], fmt: str) -> CapturedTrace:
        am = self.attr_map
        obs = self._sorted(obs)
        ids = {o["id"] for o in obs}
        roots = [o for o in obs if not o.get("parentObservationId") or o["parentObservationId"] not in ids]
        gens = [o for o in obs if o.get("type") == "GENERATION"]

        tid = str(trace["id"])
        user = self._read(_user_text, trace.get("input"), tid, "trace input")
        if user is None and roots:
            user = self._read(_user_text, roots[0].get("input"), tid, "root observation input")
        if user is None:
            user = next((u for u in (last_text(_chat(g.get("input")), "user") for g in gens) if u is not None), None)

        reply = self._read(_reply_text, trace.get("output"), tid, "trace output")
        if reply is None and roots:
            reply = self._read(_reply_text, roots[-1].get("output"), tid, "root observation output")
        if reply is None and gens:
            reply = self._read(_reply_text, gens[-1].get("output"), tid, "last generation output")

        tool_names = set(am.read_tools) | set(am.write_tools) | set(am.retrieval_tools)
        calls: list[ToolCall] = []
        retrieved: list[str] = []
        for o in obs:
            kind = o.get("type")
            name = o.get("name") or "unknown"
            if kind == "TOOL" or (kind == "SPAN" and name in tool_names):
                meta = o.get("metadata") if isinstance(o.get("metadata"), dict) else {}
                captured = o.get("output") is not None
                error = None
                if o.get("level") == "ERROR":
                    error = o.get("statusMessage") or "error"
                calls.append(ToolCall(
                    name=name,
                    arguments=as_args(o.get("input")),
                    result=maybe_json(o.get("output")) if captured else None,
                    result_captured=captured,
                    error=error,
                    call_id=meta.get("tool_call_id") or meta.get("call_id") or meta.get("gen_ai.tool.call.id"),
                    side_effect=am.side_effect(name),
                    started_at=o.get("startTime"),
                    duration_ms=duration_ms(o.get("startTime"), o.get("endTime")),
                ))
            elif kind == "RETRIEVER":
                retrieved.extend(doc_ids(o.get("output")))

        model_msgs = [(_chat(g.get("input")), _chat(g.get("output"))) for g in gens]
        merge_message_tool_calls(calls, model_msgs, am.side_effect)
        for c in calls:
            if c.name in am.retrieval_tools and c.result_captured:
                retrieved.extend(doc_ids(c.result))

        turn = Turn(user=user, reply=reply, tool_calls=calls, retrieved_doc_ids=list(dict.fromkeys(retrieved)),
                    started_at=trace.get("timestamp") or (obs[0].get("startTime") if obs else None))

        return CapturedTrace(
            source=self.name,
            trace_id=str(trace["id"]),
            turns=[turn],
            conversation_id=str(trace["sessionId"]) if trace.get("sessionId") else None,
            identity=self._identity(trace, roots),
            state_version=self._state_version(trace, roots, gens),
            status=self._status(roots, gens),
            captured_at=trace.get("timestamp") or (obs[0].get("startTime") if obs else None),
            url=self._url(trace),
            format=fmt,
        )

    def _parse_otel(self, trace: dict, obs: list[dict]) -> list[CapturedTrace]:
        """Map observations that carry gen_ai attributes through the OpenTelemetry importer."""
        spans = []
        for o in obs:
            start = to_nanos(o.get("startTime"))
            if start is None:
                continue
            meta = o.get("metadata") if isinstance(o.get("metadata"), dict) else {}
            attrs = meta.get("attributes") if isinstance(meta.get("attributes"), dict) else \
                {k: v for k, v in meta.items() if str(k).startswith(("gen_ai.", "app.", "user.", "enduser."))}
            resource = meta.get("resourceAttributes") if isinstance(meta.get("resourceAttributes"), dict) else {}
            spans.append(Span(trace_id=str(trace["id"]), span_id=str(o["id"]), parent_id=o.get("parentObservationId"),
                              name=o.get("name") or "", start=start, end=to_nanos(o.get("endTime")), attrs=attrs,
                              resource=resource, events=[], error=o.get("level") == "ERROR",
                              status_message=o.get("statusMessage")))
        captured = OtelImporter(self.attr_map).parse({"trace_id": str(trace["id"]), "spans": spans})
        ids = {o["id"] for o in obs}
        roots = [o for o in obs if not o.get("parentObservationId") or o["parentObservationId"] not in ids]
        fallback = self._identity(trace, roots)
        for c in captured:
            c.source = self.name
            c.conversation_id = c.conversation_id or (str(trace["sessionId"]) if trace.get("sessionId") else None)
            for f in ("user_id", "tenant", "source"):
                if getattr(c.identity, f) is None:
                    setattr(c.identity, f, getattr(fallback, f))
            c.identity.roles = c.identity.roles or fallback.roles
            c.identity.permissions = c.identity.permissions or fallback.permissions
            c.captured_at = trace.get("timestamp") or c.captured_at
            c.url = self._url(trace)
            c.format = (c.format or "") + OTEL_SUFFIX
            self._fill_from_observations(c, obs, roots)
        return captured

    def _fill_from_observations(self, c: CapturedTrace, obs: list[dict], roots: list[dict]) -> None:
        """Fill what the spans left out from Langfuse's own observation fields.

        Langfuse maps GenAI prompts and completions, and tool arguments and
        results, onto each observation's `input` and `output`. Whether the
        attributes also stay in `metadata.attributes` isn't documented, so the
        importer reads both. Values from the spans win; these only fill gaps.
        """
        tid = c.trace_id

        def ms(iso):
            ns = to_nanos(iso)
            return ns // 1_000_000 if ns is not None else None

        ordered = self._sorted(obs)
        by_start: dict = {}
        tools_by_id: dict = {}
        tools_by_start: dict = {}
        for o in ordered:
            meta = o.get("metadata") if isinstance(o.get("metadata"), dict) else {}
            attrs = meta.get("attributes") if isinstance(meta.get("attributes"), dict) else meta
            if o.get("type") == "TOOL":
                cid = attrs.get("gen_ai.tool.call.id") or meta.get("tool_call_id")
                if cid:
                    tools_by_id.setdefault(str(cid), o)
                tools_by_start.setdefault(ms(o.get("startTime")), o)
            else:
                by_start.setdefault(ms(o.get("startTime")), o)

        for turn in c.turns:
            src = by_start.get(ms(turn.started_at))
            if src is None and len(c.turns) == 1 and roots:
                src = roots[0]
            if src is not None:
                if turn.user is None:
                    turn.user = self._read(_user_text, src.get("input"), tid, "observation input")
                if turn.reply is None:
                    turn.reply = self._read(_reply_text, src.get("output"), tid, "observation output")
            for call in turn.tool_calls:
                o = tools_by_id.get(call.call_id) if call.call_id else None
                o = o or tools_by_start.get(ms(call.started_at))
                if o is None:
                    continue
                if call.arguments is None and o.get("input") is not None:
                    call.arguments = as_args(o["input"])
                if not call.result_captured and o.get("output") is not None:
                    call.result = maybe_json(o["output"])
                    call.result_captured = True
                    if call.name in self.attr_map.retrieval_tools:
                        turn.retrieved_doc_ids = list(dict.fromkeys(turn.retrieved_doc_ids + doc_ids(call.result)))

        gens = [o for o in ordered if o.get("type") == "GENERATION"]
        prompt, model = _prompt_and_model(gens)
        c.state_version.prompt = c.state_version.prompt or prompt
        c.state_version.model = c.state_version.model or model

    def _lookup(self, trace: dict, roots: list[dict], keys: tuple[str, ...]) -> tuple[Any, Optional[str]]:
        """First value for any of `keys`: trace metadata, then root observation metadata, then key:value tags."""
        metas = [("trace metadata", trace.get("metadata"))] + [("observation metadata", r.get("metadata")) for r in roots]
        tags = tag_values(trace.get("tags"))
        for key in keys:
            for label, meta in metas:
                if isinstance(meta, dict) and meta.get(key) not in (None, ""):
                    return meta[key], f"{label} {key}"
            if tags.get(key):
                return tags[key], f"trace tag {key}"
        return None, None

    def _identity(self, trace: dict, roots: list[dict]) -> Identity:
        am = self.attr_map
        user_id = trace.get("userId")
        if user_id is None:
            user_id, _ = self._lookup(trace, roots, am.user_id)
        tenant, w1 = self._lookup(trace, roots, am.tenant)
        roles, w2 = self._lookup(trace, roots, am.roles)
        perms, w3 = self._lookup(trace, roots, am.permissions)
        found = [w for w in (w1, w2, w3) if w]
        return Identity(user_id=str(user_id) if user_id is not None else None,
                        tenant=str(tenant) if tenant is not None else None,
                        roles=as_list(roles), permissions=as_list(perms),
                        source=", ".join(found) if found else None)

    def _state_version(self, trace: dict, roots: list[dict], gens: list[dict]) -> StateVersion:
        am = self.attr_map

        def get(keys):
            v, _ = self._lookup(trace, roots, keys)
            return str(v) if v is not None else None

        prompt, model = _prompt_and_model(gens)
        return StateVersion(data=get(am.data), policy=get(am.policy), prompt=get(am.prompt) or prompt,
                            model=model, fixture=get(am.fixture))

    @staticmethod
    def _status(roots: list[dict], gens: list[dict]) -> str:
        """cut_off when a generation started and never ended; error when the run ended with an ERROR level."""
        if any(g.get("startTime") and not g.get("endTime") for g in gens):
            return "cut_off"
        last_gen = gens[-1] if gens else None
        if any(r.get("level") == "ERROR" for r in roots) or (last_gen and last_gen.get("level") == "ERROR"):
            return "error"
        return "ok"

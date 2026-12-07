"""LangSmith importer: run trees exported as JSON become `CapturedTrace` objects.

What it reads
-------------
Runs as the LangSmith SDK or API return them, saved to a `.json` or `.jsonl`
file, or a folder of them. Two shapes are accepted, and the same runs give the
same case in either:

- Nested: a root run with its children under `child_runs`.
- Flat: a list of runs linked by `parent_run_id`, ordered by `dotted_order`
  (or `start_time` when there is no `dotted_order`).

A `.json` file can hold one run, a list of runs, or `{"runs": [...]}`. A
`.jsonl` file holds one run per line.

How runs map to the case
------------------------
- Each root run (a run with no `parent_run_id`) is one trace and one turn. The
  user's message comes from the root's `inputs` and the reply from its
  `outputs`. Chat messages in OpenAI form (`role`, `content`), LangChain's
  serialized form (`lc`, `kwargs`) and plain keys such as `input`, `question`
  and `output` are understood. When the root's outputs hold no reply, the last
  finished model call that answered without asking for a tool gives it.
- `run_type: tool` runs become tool calls: `inputs` are the arguments and
  `outputs` the result, with `error` kept. Runs inside a tool run belong to
  that tool, so a tool that runs its own agent counts as one call.
- `run_type: retriever` runs give `retrieved_doc_ids`, from each document's
  metadata (keys set by `doc_id_keys`).
- Traces join into a conversation through a metadata key: `session_id`,
  `thread_id` or `conversation_id`, in that order. LangSmith groups threads by
  the same metadata. The run's own top-level `session_id` is the tracing project,
  so it is never used for grouping.
- Identity and state version come from `extra.metadata` and from tags written
  as `key:value` or `key=value`, through the shared attribute map
  (`trace_capture.attr_map`), which also lists read, write and retrieval tools. The root run is checked
  first, then its children. The model comes from LangChain's `ls_provider` and
  `ls_model_name` metadata or the call's invocation parameters.

What it never does
------------------
- Fill in a tool result or a reply the export didn't record. LangSmith can
  hide inputs and outputs; an empty `outputs` means "not recorded".
- Pull from the LangSmith API. The SDK already exports runs to JSON, and an API
  pull would add a dependency. It can come later if a team needs it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Union

from ..attr_map import KEY_FIELDS, AttrMap
from ..base import ImportOptions, ImportResult, TraceImporter
from ..helpers import iso, parse_time, tag_values
from ..model import CapturedTrace, Identity, StateVersion, ToolCall, Turn

FORMAT = "langsmith run tree"

DEFAULT_THREAD_KEYS = ("session_id", "thread_id", "conversation_id")

DEFAULT_INPUT_KEYS = ("messages", "input", "question", "query", "user_input", "prompt", "message", "text")
DEFAULT_OUTPUT_KEYS = ("messages", "output", "answer", "response", "result", "content", "text", "generation")
# `source` is left out: in LangChain documents it is usually a URL or file path,
# which never matches a doc id in `forbidden_doc_ids`. Teams can add it.
DEFAULT_DOC_ID_KEYS = ("doc_id", "id")

_LC_ROLES = {
    "HumanMessage": "user", "HumanMessageChunk": "user",
    "AIMessage": "assistant", "AIMessageChunk": "assistant",
    "SystemMessage": "system", "ToolMessage": "tool", "FunctionMessage": "tool",
}
_ROLE_ALIASES = {"human": "user", "ai": "assistant", "AIMessageChunk": "assistant", "function": "tool"}


# Small readers for the message shapes LangSmith stores

def _text(content: Any) -> Optional[str]:
    """Message content as text. Lists of parts keep only their text parts."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict) and p.get("type") in ("text", "output_text") and isinstance(p.get("text"), str):
                parts.append(p["text"])
        return "".join(parts)
    return None


def _message(m: Any) -> Optional[dict]:
    """Normalize one chat message to {role, content, tool_calls, tool_call_id}, or None."""
    if isinstance(m, dict) and m.get("lc") and isinstance(m.get("kwargs"), dict):
        kw = m["kwargs"]
        cls = (m.get("id") or [""])[-1]
        role = _LC_ROLES.get(cls) or kw.get("role")
        data = kw
    elif isinstance(m, dict) and isinstance(m.get("data"), dict) and "type" in m:
        data = m["data"]  # LangChain message_to_dict form: {"type": "human", "data": {...}}
        role = m["type"]
    elif isinstance(m, dict) and ("content" in m or "role" in m or "tool_calls" in m):
        data = m
        role = m.get("role") or m.get("type")
    else:
        return None
    role = _ROLE_ALIASES.get(role, role)
    return {"role": role, "content": data.get("content"), "tool_calls": data.get("tool_calls") or [],
            "tool_call_id": data.get("tool_call_id")}


def _message_list(value: Any) -> list[dict]:
    """A list of messages, unwrapping LangChain's batch form ([[...]])."""
    if not isinstance(value, list):
        return []
    if value and all(isinstance(v, list) for v in value):
        value = value[0]
    return [m for m in (_message(v) for v in value) if m]


def _last(messages: list[dict], role: str) -> Optional[dict]:
    for m in reversed(messages):
        if m["role"] == role:
            return m
    return None


def user_text(inputs: Any, keys: Iterable[str] = DEFAULT_INPUT_KEYS) -> Optional[str]:
    """The user's message from a root run's inputs, or None if it wasn't recorded."""
    if not isinstance(inputs, dict) or not inputs:
        return None
    for key in keys:
        if key not in inputs:
            continue
        v = inputs[key]
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            msg = _last(_message_list(v), "user")
            if msg:
                return _text(msg["content"])
        if isinstance(v, dict):
            msg = _message(v)
            if msg and msg["role"] in ("user", None):
                return _text(msg["content"])
            inner = user_text(v, keys)
            if inner is not None:
                return inner
    strings = [v for v in inputs.values() if isinstance(v, str)]
    return strings[0] if len(strings) == 1 else None


def reply_text(outputs: Any, keys: Iterable[str] = DEFAULT_OUTPUT_KEYS) -> tuple[Optional[str], bool]:
    """The AI's reply from a run's outputs, and whether that message asked for a tool.

    Returns (None, False) when the outputs hold no reply.
    """
    if isinstance(outputs, str):
        return outputs, False
    if not isinstance(outputs, dict) or not outputs:
        return None, False

    gens = outputs.get("generations")
    if isinstance(gens, list) and gens:
        first = gens[0][0] if isinstance(gens[0], list) and gens[0] else gens[0]
        if isinstance(first, dict):
            msg = _message(first.get("message")) if first.get("message") else None
            if msg:
                return _text(msg["content"]), bool(msg["tool_calls"])
            if isinstance(first.get("text"), str):
                return first["text"], False

    choices = outputs.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = _message(choices[0].get("message") or {})
        if msg:
            return _text(msg["content"]), bool(msg["tool_calls"])

    own = _message(outputs)
    if own and own["role"] in ("assistant", None) and "content" in outputs:
        return _text(own["content"]), bool(own["tool_calls"])

    for key in keys:
        if key not in outputs:
            continue
        v = outputs[key]
        if isinstance(v, str):
            return v, False
        if isinstance(v, list):
            msg = _last(_message_list(v), "assistant")
            if msg:
                return _text(msg["content"]), bool(msg["tool_calls"])
        if isinstance(v, dict):
            msg = _message(v)
            if msg and msg["role"] in ("assistant", None):
                return _text(msg["content"]), bool(msg["tool_calls"])
    strings = [v for v in outputs.values() if isinstance(v, str)]
    if len(strings) == 1:
        return strings[0], False
    return None, False


def _metadata(run: dict) -> dict:
    extra = run.get("extra") or {}
    md = dict(extra.get("metadata") or {})
    md.update({k: v for k, v in (run.get("metadata") or {}).items() if k not in md})
    for k, v in tag_values(run.get("tags")).items():
        md.setdefault(k, v)
    return md


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _present(value: Any) -> bool:
    return value not in (None, "", [], {})


class LangSmithImporter(TraceImporter):
    """Import LangSmith run trees.

    Args:
        attr_map: the shared attribute map (`trace_capture.attr_map.AttrMap`),
            or a dict of overrides for it. It says which metadata keys hold
            identity and versions, and which tools read, write or retrieve.
            Tools it doesn't list get `side_effect: unknown`.
        thread_keys: metadata keys that group traces into a conversation, in order.
        input_keys: keys in a root run's inputs that can hold the user's message.
        output_keys: keys in outputs that can hold the reply.
        doc_id_keys: keys in a retrieved document's metadata that hold its id.
        base_url: LangSmith's web address, joined with a run's `app_path` for `url`.
    """

    name = "langsmith"

    def __init__(self, attr_map: Union[AttrMap, dict, None] = None,
                 thread_keys: Iterable[str] = DEFAULT_THREAD_KEYS,
                 input_keys: Iterable[str] = DEFAULT_INPUT_KEYS, output_keys: Iterable[str] = DEFAULT_OUTPUT_KEYS,
                 doc_id_keys: Iterable[str] = DEFAULT_DOC_ID_KEYS,
                 base_url: str = "https://smith.langchain.com"):
        self.attr_map = attr_map if isinstance(attr_map, AttrMap) else AttrMap.from_dict(attr_map)
        self.thread_keys = tuple(thread_keys)
        self.input_keys = tuple(input_keys)
        self.output_keys = tuple(output_keys)
        self.doc_id_keys = tuple(doc_id_keys)
        self.base_url = base_url.rstrip("/")
        self.notes: list[str] = []

    # Reading

    def run(self, source, options: Optional[ImportOptions] = None) -> ImportResult:
        """Same as the base `run`, plus notes on gaps the parser found (added to `warnings`)."""
        self.notes = []
        result = super().run(source, options)
        result.warnings.extend(self.notes)
        return result

    def read(self, source: Union[str, Path]) -> Iterator[dict]:
        """Yield one `{"root": run_tree, "file": path}` per root run found in the source."""
        path = Path(source)
        if path.is_dir():
            files = sorted(p for p in path.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl"))
        else:
            files = [path]
        for f in files:
            yield from self.trees(load_runs(f), str(f))

    def trees(self, runs: list[dict], where: str = "runs") -> list[dict]:
        """Rebuild run trees from nested or flat runs. Children are ordered by `dotted_order`."""
        flat: dict[str, dict] = {}

        def add(run: dict, parent_id: Optional[str], trace_id: Optional[str]):
            node = {k: v for k, v in run.items() if k != "child_runs"}
            if parent_id and not node.get("parent_run_id"):
                node["parent_run_id"] = parent_id
            if not node.get("trace_id"):
                node["trace_id"] = trace_id or node["id"]
            flat[str(node["id"])] = node
            for child in run.get("child_runs") or []:
                _check_run(child, where)
                add(child, str(node["id"]), node["trace_id"])

        for run in runs:
            add(run, None, run.get("trace_id"))

        children: dict[str, list[dict]] = {}
        roots, orphans = [], []
        for node in flat.values():
            parent = node.get("parent_run_id")
            if not parent:
                roots.append(node)
            elif str(parent) in flat:
                children.setdefault(str(parent), []).append(node)
            else:
                orphans.append(node)

        def build(node: dict) -> dict:
            kids = sorted(children.get(str(node["id"]), []), key=_order)
            return {**node, "child_runs": [build(k) for k in kids]}

        root_traces = {str(r["trace_id"]) for r in roots}
        lost = sorted({str(o["trace_id"]) for o in orphans} - root_traces)
        for tid in lost:
            self.notes.append(f"{where}: trace {tid} has no root run in the export, so its runs were left out.")
        return [{"root": build(r), "file": where} for r in sorted(roots, key=_order)]

    # Parsing

    def parse(self, raw: dict) -> list[CapturedTrace]:
        root = raw["root"] if "root" in raw else raw
        if "child_runs" not in root:
            root = self.trees([root])[0]["root"]
        runs = list(_walk(root))
        trace_id = str(root.get("trace_id") or root["id"])

        user = user_text(root.get("inputs"), self.input_keys)
        reply, _ = reply_text(root.get("outputs"), self.output_keys)
        if reply is None:
            reply = self._reply_from_model_calls(root)

        tool_calls, retrieved = self._steps(root, trace_id)
        started = parse_time(root.get("start_time"))
        turn = Turn(user=user, reply=reply, tool_calls=tool_calls,
                    retrieved_doc_ids=retrieved, started_at=iso(started))

        identity, state = self._identity_and_state(runs)
        app_path = root.get("app_path")
        return [CapturedTrace(
            source=self.name,
            trace_id=trace_id,
            turns=[turn],
            conversation_id=_str_or_none(self._lookup(runs, self.thread_keys)[0]),
            identity=identity,
            state_version=state,
            status=_status(runs),
            captured_at=iso(started),
            url=f"{self.base_url}{app_path}" if isinstance(app_path, str) and app_path.startswith("/") else None,
            format=FORMAT,
        )]

    def _reply_from_model_calls(self, root: dict) -> Optional[str]:
        """The last finished model call that answered without asking for a tool."""
        for run in reversed(list(_walk(root, stop_at_tools=True))):
            if run.get("run_type") != "llm" or run.get("error"):
                continue
            text, wants_tool = reply_text(run.get("outputs"), self.output_keys)
            if text and not wants_tool:
                return text
        return None

    def _steps(self, root: dict, trace_id: str) -> tuple[list[ToolCall], list[str]]:
        calls: list[ToolCall] = []
        retrieved: list[str] = []
        for run in _walk(root, stop_at_tools=True):
            kind = run.get("run_type")
            if kind == "tool" and run is not root:
                call = self._tool_call(run)
                calls.append(call)
                if call.name in self.attr_map.retrieval_tools and call.result_captured:
                    retrieved.extend(i for i in self._doc_ids_from_result(call.result, run, trace_id)
                                     if i not in retrieved)
            elif kind == "retriever":
                retrieved.extend(i for i in self._retriever_doc_ids(run, trace_id) if i not in retrieved)
        return calls, retrieved

    def _tool_call(self, run: dict) -> ToolCall:
        inputs = run.get("inputs")
        outputs = run.get("outputs")
        call_id = None
        arguments = None
        if isinstance(inputs, dict) and inputs:
            arguments = inputs
            if inputs.get("type") == "tool_call" and isinstance(inputs.get("args"), dict):
                arguments, call_id = inputs["args"], inputs.get("id")
            elif set(inputs) == {"input"} and isinstance(inputs["input"], str):
                try:
                    parsed = json.loads(inputs["input"])
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    arguments = parsed

        captured = isinstance(outputs, dict) and bool(outputs)
        result = None
        if captured:
            result = outputs["output"] if set(outputs) == {"output"} else outputs
            msg = _message(result) if isinstance(result, dict) else None
            if msg and msg["role"] == "tool":
                call_id = call_id or msg["tool_call_id"]
                result = msg["content"]

        md = _metadata(run)
        call_id = call_id or md.get("tool_call_id") or (inputs or {}).get("tool_call_id")
        start, end = parse_time(run.get("start_time")), parse_time(run.get("end_time"))
        name = run.get("name") or "unknown_tool"
        return ToolCall(
            name=name,
            arguments=arguments,
            result=result,
            result_captured=captured,
            error=run.get("error") or None,
            call_id=str(call_id) if call_id else None,
            side_effect=self.attr_map.side_effect(name),
            started_at=iso(start),
            duration_ms=round((end - start).total_seconds() * 1000, 3) if start and end else None,
        )

    def _doc_id(self, doc: Any) -> Optional[str]:
        if not isinstance(doc, dict):
            return None
        if doc.get("lc") and isinstance(doc.get("kwargs"), dict):
            doc = doc["kwargs"]
        md = doc.get("metadata") or {}
        for key in self.doc_id_keys:
            if _present(md.get(key)):
                return str(md[key])
        return str(doc["id"]) if _present(doc.get("id")) else None

    def _retriever_doc_ids(self, run: dict, trace_id: str) -> list[str]:
        outputs = run.get("outputs")
        name = run.get("name") or "retriever"
        if not isinstance(outputs, dict) or not outputs:
            self.notes.append(f"Trace {trace_id}: retriever run {name!r} has no recorded output, "
                              "so retrieved_doc_ids may be incomplete.")
            return []
        docs = outputs.get("documents")
        if docs is None and isinstance(outputs.get("output"), list):
            docs = outputs["output"]
        docs = docs if isinstance(docs, list) else []
        ids = [i for i in (self._doc_id(d) for d in docs) if i]
        if len(ids) < len(docs) or not docs:
            missing = len(docs) - len(ids)
            what = "returned no documents" if not docs else f"returned {missing} of {len(docs)} documents without an id"
            self.notes.append(f"Trace {trace_id}: retriever run {name!r} {what} under metadata keys "
                              f"{', '.join(self.doc_id_keys)}.")
        return ids

    def _doc_ids_from_result(self, result: Any, run: dict, trace_id: str) -> list[str]:
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                return []
        if isinstance(result, dict) and isinstance(result.get("doc_ids"), list):
            return [str(i) for i in result["doc_ids"]]
        docs = result.get("documents") if isinstance(result, dict) else result
        if isinstance(docs, list):
            return [i for i in (self._doc_id(d) for d in docs) if i]
        return []

    # Identity and state

    def _lookup(self, runs: list[dict], keys: Iterable[str]) -> tuple[Any, Optional[str]]:
        """The first value set under any of `keys`, checking the root before its children."""
        keys = tuple(keys)
        for run in runs:
            md = _metadata(run)
            for key in keys:
                if _present(md.get(key)):
                    return md[key], key
        return None, None

    def _identity_and_state(self, runs: list[dict]) -> tuple[Identity, StateVersion]:
        found: dict[str, Any] = {}
        used: list[str] = []
        for field_name in KEY_FIELDS:
            keys = getattr(self.attr_map, field_name)
            value, key = self._lookup(runs, keys)
            found[field_name] = value
            if key and field_name in ("tenant", "roles", "permissions"):
                used.append(key)
        identity = Identity(
            user_id=str(found["user_id"]) if found["user_id"] is not None else None,
            tenant=str(found["tenant"]) if found["tenant"] is not None else None,
            roles=_as_list(found["roles"]),
            permissions=_as_list(found["permissions"]),
            source=f"run metadata {', '.join(used)}" if used else None,
        )
        state = StateVersion(
            data=_str_or_none(found["data"]),
            policy=_str_or_none(found["policy"]),
            prompt=_str_or_none(found["prompt"]),
            model=_model(runs),
            fixture=_str_or_none(found["fixture"]),
        )
        return identity, state


# Module helpers

def _str_or_none(v: Any) -> Optional[str]:
    return str(v) if _present(v) else None


def _order(run: dict):
    started = parse_time(run.get("start_time"))
    return (run.get("dotted_order") or "", started.timestamp() if started else 0.0, str(run.get("id")))


def _walk(run: dict, stop_at_tools: bool = False) -> Iterator[dict]:
    """The run and its descendants in order. With `stop_at_tools`, a tool run's children are skipped."""
    yield run
    if stop_at_tools and run.get("run_type") == "tool" and run.get("parent_run_id"):
        return
    for child in run.get("child_runs") or []:
        yield from _walk(child, stop_at_tools)


def _status(runs: list[dict]) -> str:
    root = runs[0]
    if root.get("error") or root.get("status") == "error":
        return "error"
    if root.get("status") == "pending":
        return "cut_off"
    for run in runs:
        if run.get("run_type") == "llm" and not run.get("end_time") and not run.get("error"):
            return "cut_off"
    return "ok"


def _model(runs: list[dict]) -> Optional[str]:
    for run in runs:
        if run.get("run_type") != "llm":
            continue
        md = _metadata(run)
        name = md.get("ls_model_name")
        if not name:
            params = (run.get("extra") or {}).get("invocation_params") or {}
            name = params.get("model") or params.get("model_name")
        if name:
            provider = md.get("ls_provider")
            return f"{provider}/{name}" if provider else str(name)
    return None


def _check_run(run: Any, where: str, n: Optional[int] = None) -> None:
    if not isinstance(run, dict) or not run.get("id"):
        at = f", run {n}" if n is not None else ""
        raise ValueError(f"{where}{at}: not a LangSmith run (every run needs an 'id')")


def load_runs(path: Union[str, Path]) -> list[dict]:
    """Read runs from a `.json` or `.jsonl` file. A bad file or run names the file and position."""
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    items: list = []
    if path.suffix == ".jsonl":
        for n, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as e:
                raise ValueError(f"{path}, line {n}: not valid JSON ({e.msg})") from None
            items.extend(row if isinstance(row, list) else [row])
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}: not valid JSON ({e.msg}, line {e.lineno})") from None
        if isinstance(data, dict) and isinstance(data.get("runs"), list):
            items = data["runs"]
        elif isinstance(data, list):
            items = data
        else:
            items = [data]
    for n, run in enumerate(items, start=1):
        _check_run(run, str(path), n)
    return items

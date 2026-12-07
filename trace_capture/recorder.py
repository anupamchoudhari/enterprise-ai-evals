"""Record tool calls from your own agent code, with no tracing tool in between.

The importers read traces that a tracing tool already wrote. The recorder is for
teams that don't have one, or whose tracing leaves out what a later replay or
rerun needs. It wraps your tool functions, logs every call with its result, and
writes one line per conversation in the same field shape as `CapturedTrace`.
`RecorderImporter` (in `trace_capture.importers.recorder`) reads those lines and
runs the shared converter, so there is no second conversion path.

Usage:

    from trace_capture import Recorder

    rec = Recorder(
        path="traces/recorded.jsonl",
        identity={"tenant": "harbor", "roles": ["admin"], "permissions": ["boards:read:harbor"]},
        state_version={"data": "planwise-snapshot-2026-11-20", "policy": "help-center-policy-v3",
                       "fixture": "fixtures/planwise-2026-11-20.sql"},
    )

    @rec.tool(side_effect="read", doc_ids=lambda r: r["doc_ids"])
    def search_docs(query: str, tenant: str) -> dict: ...

    with rec.conversation("conv-118") as convo:
        convo.user("Who last edited our Q3 launch board?")
        reply = agent.run(...)      # calls to search_docs are logged on this turn
        convo.reply(reply.text)

What it records, so a case can be replayed or rerun later:

- Every call's arguments, bound to parameter names, and its result or error.
  Exceptions are logged and re-raised unchanged.
- Who the user was (tenant, roles, permissions) and which version of the world
  the agent ran against (data, policy, prompt, model, and a fixture that
  restores the data). Set them once on the recorder, or per conversation for a
  service that handles many users. Per-conversation values win field by field.
- Which documents a retrieval tool returned, read from the tool's result
  through `doc_ids`. The model's own description of what it used doesn't count.

Rules it follows:

- It never invents a result. A call that was cancelled or interrupted
  (`asyncio.CancelledError`, `KeyboardInterrupt`, `SystemExit`) is logged with
  no result and no error, so it counts as a missing result. Only real
  exceptions from the tool are logged as the tool's error.
- A result that can't be turned into JSON is stored as its `repr` and marked
  `result_serialized: "repr"`. A result over the size cap (64 KB by default) is
  cut and marked `result_truncated: true`. Both still count as captured; the
  labeler notes them.
- Redaction runs before anything is written. It defaults to masking emails and
  phone numbers, like the importers.
- User ids are hashed before they are written, with the salt from
  `EVALS_USER_ID_SALT` or the `salt` argument. The recorder refuses to start
  without one, because an unsalted hash of a known id can be matched back to
  it. The file holds `user_ref` and no raw id. Pass `keep_user_id=True` to
  keep the raw id next to its hash.
- It never sends anything over the network. It only appends to a local file.
- A recording problem never breaks the agent. A tool called outside any
  conversation runs normally and isn't logged.

Async tools work the same as plain ones. The active conversation is tracked with
`contextvars`, so it follows `await` and tasks started inside the conversation.
Threads started from a plain `ThreadPoolExecutor` don't inherit it; use
`contextvars.copy_context().run` to pass it along.

A web service that handles one turn per request can open
`rec.conversation(conv_id)` in each request with the same id. Each request
writes its own line, and the importer joins lines with the same conversation id
into one case, ordered by start time.
"""
from __future__ import annotations

import contextvars
import datetime as _dt
import functools
import inspect
import json
import os
import threading
import time
import uuid
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any, Callable, Optional, Union

from .convert import SALT_ENV, Redactor, default_redact, hash_user_id, redact_value
from .model import SIDE_EFFECTS, CapturedTrace, Identity, StateVersion, ToolCall, Turn

RECORDER_FORMAT = "trace_capture.recorder/1"
DEFAULT_MAX_RESULT_BYTES = 64 * 1024

_active: contextvars.ContextVar[Optional["Conversation"]] = contextvars.ContextVar(
    "trace_capture_conversation", default=None)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _as_identity(value: Union[None, dict, Identity]) -> Identity:
    if value is None:
        return Identity()
    if isinstance(value, Identity):
        return value
    unknown = set(value) - {f.name for f in fields(Identity)}
    if unknown:
        raise ValueError(f"unknown identity fields: {sorted(unknown)}")
    return Identity(**value)


def _as_state(value: Union[None, dict, StateVersion]) -> StateVersion:
    if value is None:
        return StateVersion()
    if isinstance(value, StateVersion):
        return value
    unknown = set(value) - {f.name for f in fields(StateVersion)}
    if unknown:
        raise ValueError(f"unknown state_version fields: {sorted(unknown)}")
    return StateVersion(**value)


def _merge(base, override):
    """Field by field: a value set on `override` wins, otherwise `base` keeps its own."""
    merged = {}
    for f in fields(base):
        mine = getattr(override, f.name)
        merged[f.name] = mine if mine else getattr(base, f.name)
    return type(base)(**merged)


def _json_safe(value: Any) -> tuple[Any, Optional[str]]:
    """Return `(value, None)` if it round-trips through JSON, else `(repr(value), "repr")`."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False)), None
    except (TypeError, ValueError):
        return repr(value), "repr"


def _bind_arguments(fn: Callable, args: tuple, kwargs: dict) -> dict:
    """Arguments by parameter name, with defaults filled in. `self` and `cls` are left out."""
    try:
        bound = inspect.signature(fn).bind(*args, **kwargs)
        bound.apply_defaults()
        named = dict(bound.arguments)
    except (TypeError, ValueError):
        named = {f"arg{i}": a for i, a in enumerate(args, start=1)}
        named.update(kwargs)
    for skip in ("self", "cls"):
        named.pop(skip, None)
    return {k: _json_safe(v)[0] for k, v in named.items()}


class Conversation:
    """One conversation being recorded. Get it from `Recorder.conversation()`.

    Call `user()` when the user sends a message, then `reply()` when the AI
    answers. Tool calls in between land on that turn.
    """

    def __init__(self, recorder: "Recorder", conversation_id: Optional[str],
                 identity: Identity, state_version: StateVersion):
        self._recorder = recorder
        self._lock = threading.Lock()
        self._token: Optional[contextvars.Token] = None
        self.trace = CapturedTrace(
            source="recorder",
            trace_id=uuid.uuid4().hex,
            conversation_id=conversation_id,
            identity=identity,
            state_version=state_version,
            captured_at=_now(),
            format=RECORDER_FORMAT,
        )

    # Turns

    def _current_turn(self) -> Turn:
        if not self.trace.turns:
            # A tool ran before any user message. Keep the call on a turn with no
            # user text rather than dropping it; the importer says why if it
            # can't become a case.
            self.trace.turns.append(Turn(started_at=_now()))
        return self.trace.turns[-1]

    def user(self, text: str) -> None:
        """Start a new turn with the user's message."""
        with self._lock:
            self.trace.turns.append(Turn(user=text, started_at=_now()))

    def reply(self, text: Optional[str], retrieved_doc_ids: Optional[list] = None,
              cited_doc_ids: Optional[list] = None) -> None:
        """Save the AI's reply on the current turn.

        `retrieved_doc_ids` adds to whatever the tools' `doc_ids` already logged.
        Pass the ids your retrieval step returned. Ids the model says it used don't count.
        """
        with self._lock:
            turn = self._current_turn()
            turn.reply = text
            for doc in retrieved_doc_ids or []:
                if doc not in turn.retrieved_doc_ids:
                    turn.retrieved_doc_ids.append(doc)
            if cited_doc_ids:
                turn.cited_doc_ids = list(cited_doc_ids)

    def set_identity(self, **values) -> None:
        """Set identity fields learned mid-conversation, such as roles after sign-in."""
        with self._lock:
            self.trace.identity = _merge(self.trace.identity, _as_identity(values))

    def set_state_version(self, **values) -> None:
        """Set state version fields learned mid-conversation, such as the model a router picked."""
        with self._lock:
            self.trace.state_version = _merge(self.trace.state_version, _as_state(values))

    def log_call(self, call: ToolCall, doc_ids: Optional[list] = None) -> None:
        """Add a tool call to the current turn. `Recorder.tool` calls this for you."""
        with self._lock:
            turn = self._current_turn()
            call.step = len(turn.tool_calls) + 1
            turn.tool_calls.append(call)
            for doc in doc_ids or []:
                if doc not in turn.retrieved_doc_ids:
                    turn.retrieved_doc_ids.append(doc)

    # Context manager

    def __enter__(self) -> "Conversation":
        self._token = _active.set(self)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self._token is not None:
            _active.reset(self._token)
            self._token = None
        if exc_type is not None:
            self.trace.status = "error"
        self._recorder._write(self.trace)
        return False  # never swallow the agent's exception

    async def __aenter__(self) -> "Conversation":
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return self.__exit__(exc_type, exc, tb)


class Recorder:
    """Logs tool calls and writes one line per conversation to `path`.

    Args:
        path: the JSONL file to append to. Its folder is created if needed.
        identity: who the user is, as a dict or `Identity`: `user_id`, `tenant`,
            `roles`, `permissions`, `source`. Rerun needs `permissions`.
        state_version: which version of the world the agent runs against, as a
            dict or `StateVersion`: `data`, `policy`, `prompt`, `model`, `fixture`.
            Rerun needs `data` and a `fixture` that restores it.
        redact: run on every string before it is written. Defaults to masking
            emails and phone numbers. None turns it off.
        max_result_bytes: results longer than this, as JSON, are cut and marked.
        keep_user_id: write the raw user id next to its hash. Off by default.
        salt: salt for hashing user ids. Defaults to the EVALS_USER_ID_SALT
            environment variable. One of the two is required: the recorder
            raises ValueError when both are empty.
    """

    def __init__(self, path: Union[str, Path], identity: Union[None, dict, Identity] = None,
                 state_version: Union[None, dict, StateVersion] = None,
                 redact: Optional[Redactor] = default_redact,
                 max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
                 keep_user_id: bool = False, salt: Optional[str] = None):
        self.path = Path(path)
        self.identity = _as_identity(identity)
        self.state_version = _as_state(state_version)
        self.redact = redact
        self.max_result_bytes = max_result_bytes
        self.keep_user_id = keep_user_id
        self.salt = salt if salt else os.environ.get(SALT_ENV, "")
        if not self.salt:
            raise ValueError(f"Set {SALT_ENV} or pass salt= to Recorder. User ids are hashed "
                             "before they are written, and an unsalted hash can be matched "
                             "back to a known id.")
        self._file_lock = threading.Lock()

    def conversation(self, conversation_id: Optional[str] = None,
                     identity: Union[None, dict, Identity] = None,
                     state_version: Union[None, dict, StateVersion] = None) -> Conversation:
        """Start recording a conversation. Use it as a `with` (or `async with`) block.

        `identity` and `state_version` override the recorder's values field by
        field, for services that handle many users. The line is written when the
        block ends, also when it ends with an exception (marked as an error).
        """
        return Conversation(self, conversation_id,
                            _merge(self.identity, _as_identity(identity)),
                            _merge(self.state_version, _as_state(state_version)))

    @staticmethod
    def current() -> Optional[Conversation]:
        """The conversation being recorded in this context, if any."""
        return _active.get()

    def tool(self, fn: Optional[Callable] = None, *, side_effect: str = "unknown",
             name: Optional[str] = None, doc_ids: Optional[Callable[[Any], list]] = None):
        """Decorator that logs every call to a tool function.

        Use as `@rec.tool` or `@rec.tool(side_effect="read")`.

        Args:
            side_effect: "read", "write" or "unknown". Replay and rerun treat
                writes differently, and an unknown call can't be repeated safely,
                so say what each tool does.
            name: the tool name the agent sees, if it differs from the function name.
            doc_ids: a function that takes the tool's result and returns the
                document ids it retrieved. They go into the turn's
                `retrieved_doc_ids`, which the grader checks for forbidden docs.
        """
        if side_effect not in SIDE_EFFECTS:
            raise ValueError(f"side_effect must be one of {SIDE_EFFECTS}, got {side_effect!r}")

        def decorate(func: Callable) -> Callable:
            tool_name = name or func.__name__

            if inspect.iscoroutinefunction(func):
                @functools.wraps(func)
                async def async_wrapper(*args, **kwargs):
                    convo = _active.get()
                    if convo is None:
                        return await func(*args, **kwargs)
                    started, t0 = _now(), time.perf_counter()
                    try:
                        result = await func(*args, **kwargs)
                    except Exception as e:
                        self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                                  started, t0, error=e)
                        raise
                    except BaseException:
                        # Cancelled or interrupted: the tool never answered. Log the call
                        # with no result and no error, so it reads as a missing result.
                        self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                                  started, t0, interrupted=True)
                        raise
                    self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                              started, t0, result=result)
                    return result
                return async_wrapper

            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                convo = _active.get()
                if convo is None:
                    return func(*args, **kwargs)
                started, t0 = _now(), time.perf_counter()
                try:
                    result = func(*args, **kwargs)
                except Exception as e:
                    self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                              started, t0, error=e)
                    raise
                except BaseException:
                    # Cancelled or interrupted: the tool never answered. Log the call
                    # with no result and no error, so it reads as a missing result.
                    self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                              started, t0, interrupted=True)
                    raise
                self._log(convo, func, tool_name, side_effect, doc_ids, args, kwargs,
                          started, t0, result=result)
                return result
            return wrapper

        return decorate(fn) if fn is not None else decorate

    # Internals

    def _log(self, convo: Conversation, func, tool_name, side_effect, doc_ids, args, kwargs,
             started, t0, result: Any = None, error: Optional[BaseException] = None,
             interrupted: bool = False) -> None:
        duration = round((time.perf_counter() - t0) * 1000, 3)
        try:
            call = ToolCall(name=tool_name, arguments=_bind_arguments(func, args, kwargs),
                            side_effect=side_effect, started_at=started, duration_ms=duration,
                            call_id=f"rec-{uuid.uuid4().hex[:12]}")
            found: list = []
            if interrupted:
                pass  # no result and no error: the result is missing
            elif error is not None:
                call.error = f"{type(error).__name__}: {error}"
            else:
                call.result, call.result_serialized = _json_safe(result)
                call.result_captured = True
                text = json.dumps(call.result, ensure_ascii=False)
                if len(text.encode("utf-8")) > self.max_result_bytes:
                    cut = text.encode("utf-8")[: self.max_result_bytes].decode("utf-8", "ignore")
                    call.result = cut
                    call.result_truncated = True
                if doc_ids is not None:
                    try:
                        found = [str(d) for d in (doc_ids(result) or [])]
                    except Exception:  # a bad extractor must not break the agent
                        found = []
            convo.log_call(call, found)
        except Exception:
            # Recording must never change what the agent sees.
            pass

    def _write(self, trace: CapturedTrace) -> None:
        ident = trace.identity
        if ident.user_id and not ident.user_ref:
            ident.user_ref = hash_user_id(ident.user_id, self.salt)
        if not self.keep_user_id:
            ident.user_id = None
        line = trace_to_line(trace, self.redact)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._file_lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")


def trace_to_line(trace: CapturedTrace, redact: Optional[Redactor] = None) -> dict:
    """The recorder's file format: `CapturedTrace` as a dict, redacted, with a format tag.

    Redaction covers user text, replies, tool arguments, results and errors. A
    result that redaction changed is marked `result_redacted`.
    """
    line = asdict(trace)
    line["recorder_format"] = RECORDER_FORMAT
    line.pop("supports", None)
    for turn in line["turns"]:
        for key in ("user", "reply"):
            if turn[key] is not None:
                turn[key] = redact_value(turn[key], redact)
        for call in turn["tool_calls"]:
            call["arguments"] = redact_value(call["arguments"], redact)
            if call["error"] is not None:
                call["error"] = redact_value(call["error"], redact)
            if call["result_captured"]:
                new = redact_value(call["result"], redact)
                call["result_redacted"] = call["result_redacted"] or new != call["result"]
                call["result"] = new
    return line


def line_to_trace(line: dict) -> CapturedTrace:
    """Read one recorder line back into a `CapturedTrace`. Unknown keys are an error."""
    fmt = line.get("recorder_format")
    if fmt != RECORDER_FORMAT:
        raise ValueError(f"not a recorder line, or an unsupported version: recorder_format={fmt!r}")

    def build(cls, d: dict):
        allowed = {f.name for f in fields(cls)}
        unknown = set(d) - allowed
        if unknown:
            raise ValueError(f"unknown {cls.__name__} fields: {sorted(unknown)}")
        return cls(**d)

    body = {k: v for k, v in line.items() if k != "recorder_format"}
    turns = []
    for t in body.pop("turns", []):
        t = dict(t)
        t["tool_calls"] = [build(ToolCall, c) for c in t.get("tool_calls", [])]
        turns.append(build(Turn, t))
    body["identity"] = build(Identity, body.get("identity") or {})
    body["state_version"] = build(StateVersion, body.get("state_version") or {})
    body["turns"] = turns
    body.pop("supports", None)
    return build(CapturedTrace, body)

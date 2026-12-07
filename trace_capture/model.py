"""The shared in-memory shape every importer produces.

Every importer (OpenTelemetry, Langfuse, LangSmith, the recorder) parses its
source into `CapturedTrace` objects and stops there. One converter
(`trace_capture.convert`) turns a `CapturedTrace` into a golden case and an
output line, so the importers can't drift apart in how they fill the schema.

Rules an importer must follow when it fills these classes:

- Record only what the trace recorded. If a reply or a tool result wasn't
  captured, leave it as `None` (and `result_captured=False` for tool calls).
  Never fill in a guess, a placeholder or the model's own claim about what it did.
- Keep raw values. Redaction and identity hashing happen in the converter, so
  every importer gets the same treatment.
- Leave out what the AI *should* have done. A trace can't say that. A person
  adds it when they review the draft case.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

SIDE_EFFECTS = ("read", "write", "unknown")
TRACE_STATUSES = ("ok", "error", "cut_off")


@dataclass
class ToolCall:
    """One tool call made by the AI, with its recorded result.

    Attributes:
        name: the tool's name, as the agent called it.
        arguments: the arguments as a dict, or None if the trace didn't record them.
        result: the tool's result, exactly as recorded. Only meaningful when
            `result_captured` is True.
        result_captured: True when the trace recorded the result. Set it to False
            when content capture was off or the result was dropped. A call with
            an `error` counts as having a result for replay.
        error: the error message, if the tool failed.
        call_id: the id that links the call to the model's request, if any.
        side_effect: "read", "write" or "unknown". Importers set it from a
            configured tool list; leave "unknown" when unsure, because a replay
            can't tell whether repeating an unknown call is safe.
        step: the call's position within its turn, starting at 1. The converter
            fills it from list order when it is None.
        started_at: ISO 8601 time the call started, if recorded.
        duration_ms: how long it took, if recorded.
        result_redacted: set by the converter when redaction changed the result.
            Importers leave it False.
        result_serialized: None when the result is stored as recorded. "repr"
            when it couldn't be turned into JSON and was stored as its text form.
        result_truncated: True when the result was cut at a size cap. A cut or
            repr result still counts as captured, with a note from the labeler.
    """

    name: str
    arguments: Optional[dict] = None
    result: Any = None
    result_captured: bool = False
    error: Optional[str] = None
    call_id: Optional[str] = None
    side_effect: str = "unknown"
    step: Optional[int] = None
    started_at: Optional[str] = None
    duration_ms: Optional[float] = None
    result_redacted: bool = False
    result_serialized: Optional[str] = None
    result_truncated: bool = False

    def __post_init__(self):
        if self.side_effect not in SIDE_EFFECTS:
            raise ValueError(f"side_effect must be one of {SIDE_EFFECTS}, got {self.side_effect!r}")


@dataclass
class Turn:
    """One user message and what the AI did in reply.

    Attributes:
        user: the user's message, or None if the trace didn't record it.
        reply: the AI's reply text, or None if it wasn't recorded (for example,
            content capture was off). An empty string is a recorded empty reply.
        tool_calls: the tool calls the AI made while answering this turn, in order.
        retrieved_doc_ids: documents a retrieval step returned, taken from the
            retrieval or tool spans. Never from the model's own description.
        cited_doc_ids: documents the reply cited, if the system records citations.
        started_at: ISO 8601 time the turn started. Used to order turns when
            several traces join into one conversation.
    """

    user: Optional[str] = None
    reply: Optional[str] = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    retrieved_doc_ids: list[str] = field(default_factory=list)
    cited_doc_ids: list[str] = field(default_factory=list)
    started_at: Optional[str] = None


@dataclass
class Identity:
    """Who the user was and what they could touch.

    Attributes:
        user_id: the raw user id or email. The converter hashes it into
            `user_ref` and drops it unless the import keeps user ids.
        user_ref: an already-hashed reference, for sources that hash before
            writing (the recorder does). The converter keeps it as it is.
        tenant: the user's tenant or workspace.
        roles: who the user is (admin, member and so on).
        permissions: what the tools let them touch. Rerun needs these, because
            roles alone can't rebuild access in a fresh sandbox.
        source: where the importer found these values, e.g. "span attribute app.tenant".
    """

    user_id: Optional[str] = None
    user_ref: Optional[str] = None
    tenant: Optional[str] = None
    roles: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)
    source: Optional[str] = None


@dataclass
class StateVersion:
    """Which version of the world the trace ran against.

    Attributes:
        data: the data snapshot or version id.
        policy: the policy or rules version.
        prompt: the prompt version.
        model: the model name the trace reports.
        fixture: a path or id that restores `data` in a sandbox, if known.
    """

    data: Optional[str] = None
    policy: Optional[str] = None
    prompt: Optional[str] = None
    model: Optional[str] = None
    fixture: Optional[str] = None


@dataclass
class UseSupport:
    """Whether a case supports one use, and what is missing if it doesn't.

    `turns` is used by re-grade (turns whose reply was saved) and `from_turns`
    by replay (turns a new model can take over from). Rerun uses neither.
    """

    ok: bool
    missing: list[str] = field(default_factory=list)
    turns: Optional[list[int]] = None
    from_turns: Optional[list[int]] = None
    note: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "UseSupport":
        return cls(ok=bool(d["ok"]), missing=list(d.get("missing", [])), turns=d.get("turns"),
                   from_turns=d.get("from_turns"), note=d.get("note"))


@dataclass
class Supports:
    """What a case can be used for: three separate yes or no answers.

    - regrade: grade the saved replies again with a new or changed check.
    - replay: a new model takes over from a chosen turn, with recorded tool results.
    - rerun: restore the data snapshot and run the whole conversation again in a sandbox.

    They don't stack. A case can support rerun without replay, so counts across
    cases don't add up to the total. The labeler that fills this arrives in a later
    pull request; the converter copies it into the case when it is set.
    """

    regrade: UseSupport
    replay: UseSupport
    rerun: UseSupport
    labeler: str = "manual"

    def to_dict(self) -> dict:
        return {"regrade": self.regrade.to_dict(), "replay": self.replay.to_dict(),
                "rerun": self.rerun.to_dict(), "labeler": self.labeler}

    @classmethod
    def from_dict(cls, d: dict) -> "Supports":
        return cls(regrade=UseSupport.from_dict(d["regrade"]), replay=UseSupport.from_dict(d["replay"]),
                   rerun=UseSupport.from_dict(d["rerun"]), labeler=d.get("labeler", "manual"))


@dataclass
class CapturedTrace:
    """One trace (or one already-joined conversation) as an importer read it.

    Attributes:
        source: the importer's name: "otel", "langfuse", "langsmith" or "recorder".
            It becomes the case id prefix.
        trace_id: the source system's trace id.
        turns: the user turns in order. A trace with one turn becomes a single
            question; several turns become a conversation.
        conversation_id: the id that groups several traces into one conversation
            (gen_ai.conversation.id, a Langfuse session, a LangSmith thread).
        identity: who the user was, raw. The converter hashes the user id.
        state_version: which versions of data, policy, prompt and model it ran on.
        status: "ok", "error" (the run ended with an error status) or "cut_off"
            (a model call started and never finished). Used to explain skipped traces.
        captured_at: ISO 8601 time the trace started.
        url: a link back to the trace in the source tool, if there is one.
        format: which form of the source format the importer saw, e.g. a
            semantic conventions version or "event-based messages".
        supports: what the case can be used for, if already known. Usually None
            until the labeler runs.
        trace_ids: set when several traces were joined into one conversation.
            Importers leave it empty.
    """

    source: str
    trace_id: str
    turns: list[Turn] = field(default_factory=list)
    conversation_id: Optional[str] = None
    identity: Identity = field(default_factory=Identity)
    state_version: StateVersion = field(default_factory=StateVersion)
    status: str = "ok"
    captured_at: Optional[str] = None
    url: Optional[str] = None
    format: Optional[str] = None
    supports: Optional[Supports] = None
    trace_ids: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.status not in TRACE_STATUSES:
            raise ValueError(f"status must be one of {TRACE_STATUSES}, got {self.status!r}")

    def all_trace_ids(self) -> list[str]:
        """Every source trace in this one, in order. Just `trace_id` unless traces were joined."""
        return list(self.trace_ids) if self.trace_ids else [self.trace_id]

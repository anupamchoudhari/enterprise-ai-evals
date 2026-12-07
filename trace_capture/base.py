"""The base class every importer extends.

An importer implements two methods:

- `read(source)` yields raw traces from a file, folder or API.
- `parse(raw)` turns one raw trace into `CapturedTrace` objects. It only parses:
  no grouping, hashing, redaction or labelling.

`run()` is shared by every importer. It reads, parses, joins traces into
conversations, sets aside traces that can't become cases, converts the rest
and, when a labeler is given, labels what each case can be used for.
"""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Union

from .convert import SALT_ENV, ConvertOptions, Redactor, convert, default_redact, short_id
from .io import merge_cases, write_jsonl
from .model import CapturedTrace, Identity, StateVersion, Supports

Labeler = Callable[[dict, dict], Optional[dict]]

SKIP_REASONS = {
    "agent_errored": "Agent errored: the run ended with an error status, so the user likely got no answer. Look at this one.",
    "cut_off": "Cut off: a model call started and never finished, usually a timeout or a crash. Look at this one.",
    "reply_not_recorded": "Reply not recorded: the call finished but content capture was off. This is a tracing gap.",
    "no_user_message": "No user message was recorded, so there is nothing to grade.",
}


@dataclass
class ImportOptions:
    """Settings for one import.

    Attributes:
        tenant: overrides the tenant in `user_context` for every case.
        persona: overrides the persona label for every case.
        slice: the dataset slice for imported cases.
        group_by: "conversation" joins traces that share a conversation id into
            one case; "trace" makes one case per trace.
        redact: run on user text, replies, tool arguments, results and errors.
            Defaults to masking emails and phone numbers. None turns it off.
        keep_user_id: keep raw user ids next to their hash.
        salt: salt for hashing user ids. Defaults to the EVALS_USER_ID_SALT environment variable.
        fixtures: path to a fixtures manifest, passed to the labeler.
        labeler: a function `(case, output) -> supports dict`. When set, its
            result goes into `trace.supports` unless a person already set it by hand.
        added: the date written to each case's `added` field. Defaults to today.
    """

    tenant: Optional[str] = None
    persona: Optional[str] = None
    slice: str = "imported"
    group_by: str = "conversation"
    redact: Optional[Redactor] = default_redact
    keep_user_id: bool = False
    salt: Optional[str] = None
    fixtures: Optional[str] = None
    labeler: Optional[Labeler] = None
    added: Optional[str] = None

    def __post_init__(self):
        if self.group_by not in ("conversation", "trace"):
            raise ValueError(f"group_by must be 'conversation' or 'trace', got {self.group_by!r}")

    def convert_options(self) -> ConvertOptions:
        return ConvertOptions(slice=self.slice, tenant=self.tenant, persona=self.persona,
                              redact=self.redact, keep_user_id=self.keep_user_id,
                              salt=self.salt, added=self.added)


@dataclass
class ImportResult:
    """What one import produced.

    Attributes:
        cases: draft golden cases.
        outputs: output lines, one per case, in the same order.
        skipped: traces that didn't become cases, each with a reason and a message.
        warnings: notes for the summary, such as hashing user ids without a salt.
        traces_read: how many raw traces were read.
    """

    cases: list[dict] = field(default_factory=list)
    outputs: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    traces_read: int = 0

    def write(self, out_dir: Union[str, Path]) -> dict:
        """Write to cases.jsonl, outputs.jsonl and skipped.jsonl in `out_dir`, merging with what is there.

        - A new case is added with its outputs.
        - A draft that the import made before is replaced when the trace changed,
          for example when the conversation grew, as long as nobody edited it.
          An edited draft is kept, with a warning. Unchanged drafts are left alone.
        - A reviewed case is never overwritten. The import keeps it and adds a warning.

        Returns counts for each outcome. Warnings go to `self.warnings`.
        """
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        counts = merge_cases(out / "cases.jsonl", out / "outputs.jsonl", self.cases, self.outputs)
        for case_id in counts.pop("kept_edited_ids"):
            self.warnings.append(
                f"Case {case_id} is a draft someone has edited since it was imported, and its trace has "
                f"changed. The import kept the edited draft; import into a new folder to see the new version.")
        for case_id in counts.pop("kept_reviewed_ids"):
            self.warnings.append(
                f"Case {case_id} was already reviewed, so this import didn't overwrite it. "
                f"Its trace has changed since; compare them by hand if the new turns matter.")
        counts["skipped"] = write_jsonl(out / "skipped.jsonl", self.skipped,
                                        key=lambda r: (r["source"], tuple(r["trace_ids"])))
        return counts


def _first(*values):
    for v in values:
        if v:
            return v
    return values[-1] if values else None


def join_conversation(traces: list[CapturedTrace]) -> CapturedTrace:
    """Join several traces of one conversation into one, ordered by start time.

    Identity and state version take the first value each trace sets, field by
    field. The status is the last trace's, since that is how the conversation ended.
    """
    if len(traces) == 1:
        return traces[0]

    def start(t: CapturedTrace):
        first_turn = next((x.started_at for x in t.turns if x.started_at), None)
        return t.captured_at or first_turn or ""

    ordered = sorted(traces, key=start)
    ids = [t.identity for t in ordered]
    svs = [t.state_version for t in ordered]
    identity = Identity(
        user_id=_first(*(i.user_id for i in ids)),
        user_ref=_first(*(i.user_ref for i in ids)),
        tenant=_first(*(i.tenant for i in ids)),
        roles=_first(*(i.roles for i in ids)) or [],
        permissions=_first(*(i.permissions for i in ids)) or [],
        source=_first(*(i.source for i in ids)),
    )
    state = StateVersion(**{k: _first(*(getattr(s, k) for s in svs))
                            for k in ("data", "policy", "prompt", "model", "fixture")})
    head = ordered[0]
    return CapturedTrace(
        source=head.source,
        trace_id=head.trace_id,
        trace_ids=[tid for t in ordered for tid in t.all_trace_ids()],
        turns=[turn for t in ordered for turn in t.turns],
        conversation_id=head.conversation_id,
        identity=identity,
        state_version=state,
        status=ordered[-1].status,
        captured_at=head.captured_at,
        url=head.url,
        format=_first(*(t.format for t in ordered)),
        supports=None,
    )


def skip_reason(trace: CapturedTrace) -> Optional[str]:
    """Why a trace can't become a case, or None if it can.

    A case needs at least one user message and a saved reply on at least one turn.
    A missing reply is often a real failure, so the reason says which kind it is.
    When neither the user message nor the reply was recorded (content capture
    off), the reason is about the reply, since that is the gap to look at.
    """
    if not trace.turns:
        return "no_user_message"
    if any(t.reply is not None for t in trace.turns):
        return None if any(t.user for t in trace.turns) else "no_user_message"
    if trace.status == "error":
        return "agent_errored"
    if trace.status == "cut_off":
        return "cut_off"
    return "reply_not_recorded"


class TraceImporter(ABC):
    """Base class for importers. Subclasses set `name` and implement `read` and `parse`."""

    name: str = ""

    @abstractmethod
    def read(self, source: Union[str, Path]) -> Iterable[dict]:
        """Yield raw traces from a file, folder or API."""

    @abstractmethod
    def parse(self, raw: dict) -> list[CapturedTrace]:
        """Turn one raw trace into captured traces. One raw trace can hold several conversations."""

    def run(self, source: Union[str, Path, list], options: Optional[ImportOptions] = None) -> ImportResult:
        """Read, parse, join into conversations, convert and label. Shared by every importer.

        `source` is a file, a folder or a list of them. Traces from every source are
        joined before conversations are built, so one conversation can span files.
        """
        options = options or ImportOptions()
        result = ImportResult()

        many = isinstance(source, (list, tuple)) and all(isinstance(s, (str, Path)) for s in source)
        sources = list(source) if many else [source]
        captured: list[CapturedTrace] = []
        for one in sources:
            for raw in self.read(one):
                result.traces_read += 1
                captured.extend(self.parse(raw))
        return self.convert_all(captured, options, result)

    def convert_all(self, captured: list[CapturedTrace], options: ImportOptions,
                    result: Optional[ImportResult] = None) -> ImportResult:
        """Join, skip, convert and label already-parsed traces."""
        result = result or ImportResult()

        groups: dict = {}
        for t in captured:
            if options.group_by == "conversation" and t.conversation_id:
                key = ("conversation", t.source, t.conversation_id)
            else:
                key = ("trace", t.source, t.trace_id)
            groups.setdefault(key, []).append(t)

        has_user_ids = False
        convert_opts = options.convert_options()
        for (kind, src, raw_id), traces in groups.items():
            trace = join_conversation(traces)
            reason = skip_reason(trace)
            if reason:
                result.skipped.append({
                    "source": src,
                    "trace_ids": trace.all_trace_ids(),
                    "conversation_id": trace.conversation_id,
                    "reason": reason,
                    "message": SKIP_REASONS[reason],
                })
                continue

            case_id = short_id(src, raw_id)

            has_user_ids = has_user_ids or bool(trace.identity.user_id)
            case, output = convert(trace, case_id, convert_opts)

            if options.labeler is not None:
                current = case["trace"].get("supports")
                if not (current and current.get("labeler") == "manual"):
                    labels = options.labeler(case, output)
                    if isinstance(labels, Supports):
                        labels = labels.to_dict()
                    if labels:
                        case["trace"]["supports"] = labels

            result.cases.append(case)
            result.outputs.append(output)

        if has_user_ids and options.salt is None and not os.environ.get(SALT_ENV):
            result.warnings.append(
                f"User ids were hashed without a salt. Set {SALT_ENV} so the hashes can't be matched to known ids.")
        return result

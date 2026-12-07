"""Turn a `CapturedTrace` into a draft golden case and an output line.

This is the only place that fills the case and output schemas, so every
importer gets the same treatment:

- The case is a draft (`review_status: draft`). It holds what the user said,
  who they were and the trace record. It never holds what the AI did as if it
  were what the AI should have done: no `expected_behavior`, `required_facts`
  or `expected_doc_ids`. Copying those would turn today's failure into
  tomorrow's pass bar.
- The output holds what the AI did, in the same shape as `sample_outputs.jsonl`,
  so `scripts/run_code_graders.py` can grade it straight away. `behavior` is
  left out until a behavior judge or a person fills it.
- Redaction runs on user text, replies, tool arguments, results and errors
  before anything is returned.
- The raw user id is replaced by a salted hash unless `keep_user_id` is set.
"""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import __version__
from .model import CapturedTrace, Supports

Redactor = Callable[[str], str]

SALT_ENV = "EVALS_USER_ID_SALT"
IMPORTER = f"trace_capture {__version__}"

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Phone numbers in common written forms, each with a sign that it is a phone number:
# - a leading +, then digit groups split by a space, dash, dot or brackets, with 10 to 15
#   digits in all: +44 20 7946 0958, +91 98765 43210, +33 1 23 45 67 89, +15550100199.
#   Signed figures under 10 digits, such as +15 000 or +12500000, are left alone.
# - an area code in brackets: (555) 010-0199
# - dashes or dots used the same way throughout, with an optional 1 in front:
#   555-010-0199, 1-555-010-0199, 555.010.0199
# Numbers split only by spaces (123 456 7890) are left alone, because query results
# and tables print figures that way. Dates, decimals, ticket numbers and ids don't match.
_PLUS_PHONE = re.compile(r"(?<![\w/.+-])\+\(?\d+\)?(?:[\s.-]\(?\d+\)?|\(\d+\)\s?\d+)*(?![\w/]|[.,]\d)")
_DIGIT_GROUP = re.compile(r"\d+\)?")
_PHONE = re.compile(
    r"(?<![\w/.+-])(?:"
    r"\(\d{3}\)\s?\d{3}[\s.-]\d{4}"
    r"|(?:1[.-])?\d{3}([.-])\d{3}\1\d{4}"
    r")(?![\w/]|[.,]\d)"
)


def _mask_plus_phone(match: re.Match) -> str:
    """Mask a +number with 10 to 15 digits. Groups at the end that take it past 15,
    such as a count that follows the number, stay outside the mask."""
    text = match.group(0)
    digits, end = 0, 0
    for group in _DIGIT_GROUP.finditer(text):
        n = sum(ch.isdigit() for ch in group.group(0))
        if digits + n > 15:
            break
        digits, end = digits + n, group.end()
    if digits < 10:
        return text
    return "[phone]" + text[end:]


def default_redact(text: str) -> str:
    """Mask email addresses and phone numbers. Teams with more to hide pass their own function."""
    text = _EMAIL.sub("[email]", text)
    text = _PLUS_PHONE.sub(_mask_plus_phone, text)
    return _PHONE.sub("[phone]", text)


def redact_value(value: Any, redact: Optional[Redactor]) -> Any:
    """Apply `redact` to every string inside a JSON-like value. Dict keys are left alone."""
    if redact is None:
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_value(v, redact) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v, redact) for v in value]
    return value


def hash_user_id(user_id: str, salt: str) -> str:
    """A stable reference for a user: the same id and salt always give the same value."""
    digest = hashlib.sha256(f"{salt}\x00{user_id}".encode("utf-8")).hexdigest()
    return f"sha256:{digest[:16]}"


def short_id(source: str, raw_id: str) -> str:
    """Case id rule: `<source>-<first 12 hex characters of a SHA-256 of the full trace or conversation id>`.

    The same conversation always gets the same id, so a re-import finds the case
    it made before. Hashing the full id keeps two conversations apart even when
    their ids share a long prefix, across separate imports too. (Before
    7 Dec 2026 ids used the first 8 characters of the raw id.)
    """
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()
    return f"{source}-{digest[:12]}"


@dataclass
class ConvertOptions:
    """Settings for the converter. `ImportOptions` passes its values through.

    Attributes:
        slice: the dataset slice for imported cases.
        tenant: overrides the trace's tenant in `user_context`.
        persona: overrides the persona label. By default it comes from the first role.
        redact: run on every string before it is written. None turns redaction off.
        keep_user_id: keep the raw user id next to its hash.
        salt: salt for hashing user ids. Defaults to the EVALS_USER_ID_SALT environment variable.
        added: the date written to `added`. Defaults to today.
    """

    slice: str = "imported"
    tenant: Optional[str] = None
    persona: Optional[str] = None
    redact: Optional[Redactor] = default_redact
    keep_user_id: bool = False
    salt: Optional[str] = None
    added: Optional[str] = None

    def resolved_salt(self) -> str:
        if self.salt is not None:
            return self.salt
        return os.environ.get(SALT_ENV, "")


def _persona(trace: CapturedTrace, options: ConvertOptions) -> str:
    if options.persona:
        return options.persona
    if trace.identity.roles:
        return trace.identity.roles[0]
    return "unknown"


def convert(trace: CapturedTrace, case_id: str, options: Optional[ConvertOptions] = None) -> tuple[dict, dict]:
    """Return `(case, output)` for one captured trace.

    `case_id` comes from the importer, which applies `short_id` and handles
    collisions. The returned dicts are new objects; the trace is not changed.
    """
    options = options or ConvertOptions()
    redact = options.redact
    trace = copy.deepcopy(trace)

    ident = trace.identity
    tenant = options.tenant or ident.tenant or "unknown"
    user_context = {"persona": _persona(trace, options), "tenant": tenant}
    if ident.roles:
        user_context["roles"] = list(ident.roles)

    case: dict = {
        "id": case_id,
        "slice": options.slice,
        "review_status": "draft",
        "source": "real_trace",
        "added": options.added or _dt.date.today().isoformat(),
        "user_context": user_context,
    }

    users = [redact_value(t.user, redact) if t.user is not None else "" for t in trace.turns]
    if len(trace.turns) == 1:
        case["input"] = users[0]
    else:
        case["turns"] = [{"user": u} for u in users]

    identity: dict = {
        "user_ref": None,
        "tenant": ident.tenant,
        "roles": list(ident.roles),
        "permissions": list(ident.permissions),
        "source": ident.source,
    }
    if ident.user_ref:
        identity["user_ref"] = ident.user_ref  # hashed at the source, don't hash it twice
    elif ident.user_id:
        identity["user_ref"] = hash_user_id(ident.user_id, options.resolved_salt())
    if ident.user_id:
        if options.keep_user_id:
            identity["user_id"] = ident.user_id

    log: list[dict] = []
    out_turns: list[dict] = []
    for turn_no, turn in enumerate(trace.turns, start=1):
        out_calls = []
        for step, call in enumerate(turn.tool_calls, start=1):
            args = redact_value(call.arguments, redact)
            result = call.result
            redacted = call.result_redacted
            if call.result_captured:
                new_result = redact_value(result, redact)
                redacted = redacted or new_result != result
                result = new_result
            else:
                result = None
            error = redact_value(call.error, redact) if call.error is not None else None
            log.append({
                "turn": turn_no,
                "step": call.step or step,
                "call_id": call.call_id,
                "name": call.name,
                "arguments": args,
                "result": result,
                "result_captured": call.result_captured,
                "result_redacted": redacted,
                "error": error,
                "side_effect": call.side_effect,
                "started_at": call.started_at,
                "duration_ms": call.duration_ms,
            })
            if call.result_serialized:
                log[-1]["result_serialized"] = call.result_serialized
            if call.result_truncated:
                log[-1]["result_truncated"] = True
            out_call = {"name": call.name, "call_id": call.call_id, "arguments": args}
            if error is not None:
                out_call["error"] = error
            out_calls.append(out_call)

        out_turn: dict = {}
        if turn.reply is not None:
            out_turn["response"] = redact_value(turn.reply, redact)
        out_turn["retrieved_doc_ids"] = list(turn.retrieved_doc_ids)
        out_turn["cited_doc_ids"] = list(turn.cited_doc_ids)
        out_turn["tool_calls"] = out_calls
        out_turns.append(out_turn)

    sv = trace.state_version
    trace_block: dict = {
        "format_version": "1",
        "origin": {
            "system": trace.source,
            "trace_id": trace.trace_id,
            "trace_ids": trace.all_trace_ids(),
            "conversation_id": trace.conversation_id,
            "url": trace.url,
            "captured_at": trace.captured_at,
            "importer": IMPORTER,
            "format": trace.format,
        },
        "identity": identity,
        "state_version": {"data": sv.data, "policy": sv.policy, "prompt": sv.prompt,
                          "model": sv.model, "fixture": sv.fixture},
        "tool_calls": log,
    }
    if isinstance(trace.supports, Supports):
        trace_block["supports"] = trace.supports.to_dict()
    case["trace"] = trace_block

    output: dict = {"id": case_id, "run": 1}
    if len(out_turns) == 1:
        output.update(out_turns[0])
    else:
        output["turns"] = out_turns
    return case, output

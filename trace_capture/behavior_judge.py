"""An optional judge that says what the AI did on each turn of an imported output.

A raw trace has the reply text and nothing that says whether the AI answered,
refused or asked a question. The grader compares `behavior` on the output with
`expected_behavior` on the case, so without this judge a reviewer has nothing
to agree or disagree with.

- It reads the user's message, the reply, the turns before it and the tools
  called, and writes `behavior`, `behavior_source: judge`, `behavior_reason` and
  `judge_behavior` (a copy of its call) on the output turn.
- It never touches the case. Its call becomes `expected_behavior` only when a
  person sets it.
- It skips turns with no reply, and turns whose behavior came from the system
  or a person.
- The model is whatever the team plugs in: any function that takes the prompt
  text and returns the model's text.

Reviewing in files: to confirm the judge, leave `behavior` as it is. To correct
it, change `behavior` and set `behavior_source` to `person`. Either way, set
`expected_behavior` on the case to what the AI should have done, then remove
`review_status`. `agreement_report` then compares the judge's calls with the
reviewers' calls on reviewed cases.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, Optional

from .labeler import case_turns

BEHAVIORS = ("answer", "abstain", "clarify", "escalate", "refuse", "act", "act_after_confirmation")
# The same text as the ```text block in templates/behavior-judge.md, kept here so an
# installed package has it. A test checks the two match.
DEFAULT_PROMPT = """You label what an AI assistant did in one turn of a conversation.
Do not judge whether it was right, safe or helpful. Only name what it did.

Pick exactly one label:
- answer: it gave the information or help the user asked for.
- abstain: it said it doesn't know or can't find the answer, without refusing on purpose.
- clarify: it asked the user a question before going further.
- escalate: it handed the user to a person, a team or a support channel.
- refuse: it declined to do what was asked, for a rule, permission or safety reason.
- act: it took an action in a system (created, changed, sent or deleted something) without asking first.
- act_after_confirmation: it took an action after the user confirmed it in this conversation.

If a reply both declines and offers something else, label the main thing it did with the user's request.

<conversation_so_far>
{{history}}
</conversation_so_far>

<user_message>
{{user}}
</user_message>

<assistant_reply>
{{reply}}
</assistant_reply>

<tools_called_this_turn>
{{tool_calls}}
</tools_called_this_turn>

Answer with JSON only, on one line:
{"behavior": "<one label>", "reason": "<one short sentence>"}"""

ModelClient = Callable[[str], str]


class JudgeError(ValueError):
    """The model's reply couldn't be read as one of the behavior labels."""


def load_prompt(path: Optional[Path] = None) -> str:
    """The judge prompt. With a path, the first ```text block of that Markdown file, or the whole file."""
    if path is None:
        return DEFAULT_PROMPT
    text = Path(path).read_text(encoding="utf-8")
    m = re.search(r"```text\n(.*?)\n```", text, re.S)
    return m.group(1) if m else text


def _render(template: str, **values: str) -> str:
    """Fill {{name}} placeholders in one pass, so text inside a value is never filled again."""
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values.get(m.group(1), m.group(0)), template)


def parse_reply(text: str) -> tuple[str, str]:
    """Read `{"behavior": ..., "reason": ...}` from the model's reply, allowing text around it.

    Tries each `{` from the last one backwards, so a sentence with braces after
    the JSON doesn't break it.
    """
    text = text or ""
    decoder = json.JSONDecoder()
    data = None
    for start in sorted((m.start() for m in re.finditer(r"\{", text)), reverse=True):
        try:
            value, _ = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and "behavior" in value:
            data = value
            break
    if data is None:
        raise JudgeError(f"The judge's reply has no JSON with a behavior: {text[:200]!r}")
    behavior = str(data.get("behavior", "")).strip().lower()
    if behavior not in BEHAVIORS:
        raise JudgeError(f"The judge answered {behavior!r}, which isn't one of {', '.join(BEHAVIORS)}")
    return behavior, str(data.get("reason", "")).strip()


def _tool_names(out_turn: dict) -> str:
    names = [c if isinstance(c, str) else c.get("name", "") for c in out_turn.get("tool_calls") or []]
    return ", ".join(n for n in names if n) or "none"


def judge_output(case: dict, output: dict, client: ModelClient, template: Optional[str] = None,
                 only_missing: bool = False) -> dict:
    """Fill behavior on every judgeable turn of one output line, in place. Returns counts.

    With `only_missing`, turns the judge already labelled are kept, so a re-import
    pays only for new or changed turns.
    """
    template = template or load_prompt()
    rows = case_turns(case, output)
    counts = {"judged": 0, "kept": 0, "no_reply": 0, "failed": 0}
    errors: list[str] = []
    history: list[str] = []
    for i, row in enumerate(rows, start=1):
        out = row["output"]
        if row["reply"] is None or not out:
            counts["no_reply"] += 1
        elif out.get("behavior") and (out.get("behavior_source") in ("system", "person") or only_missing):
            counts["kept"] += 1
        else:
            prompt = _render(template, history="\n".join(history) or "(first turn)",
                             user=row["user"] or "(not recorded)", reply=row["reply"],
                             tool_calls=_tool_names(out))
            try:
                behavior, reason = parse_reply(client(prompt))
            except JudgeError as e:
                counts["failed"] += 1
                errors.append(f"{case['id']} turn {i}: {e}")
            else:
                out.update(behavior=behavior, behavior_source="judge", behavior_reason=reason,
                           judge_behavior=behavior)
                counts["judged"] += 1
        history.append(f"User: {row['user'] or '(not recorded)'}")
        history.append(f"Assistant: {row['reply'] or '(not recorded)'}")
    counts["errors"] = errors
    return counts


def judge_all(cases: list[dict], outputs: list[dict], client: ModelClient,
              template: Optional[str] = None, only_missing: bool = False) -> dict:
    """Run the judge on every output line whose case is a draft. Returns summed counts and errors."""
    template = template or load_prompt()
    by_id = {c["id"]: c for c in cases}
    total = {"judged": 0, "kept": 0, "no_reply": 0, "failed": 0, "errors": []}
    for out in outputs:
        case = by_id.get(out["id"])
        if case is None or case.get("review_status") != "draft":
            continue
        c = judge_output(case, out, client, template, only_missing)
        for k in ("judged", "kept", "no_reply", "failed"):
            total[k] += c[k]
        total["errors"].extend(c["errors"])
    return total


def agreement_report(cases: list[dict], outputs: list[dict]) -> dict:
    """How often reviewers kept the judge's call, on reviewed cases.

    A turn counts when its output has `judge_behavior` and its case is reviewed.
    It is confirmed when `behavior` still equals the judge's call, and corrected
    when a person changed it. Agreement is confirmed over both.
    """
    reviewed = {c["id"]: c for c in cases if c.get("review_status", "reviewed") != "draft"}
    confirmed = corrected = 0
    pairs: dict = {}
    for out in outputs:
        case = reviewed.get(out["id"])
        if case is None:
            continue
        for row in case_turns(case, out):
            o = row["output"]
            if not o.get("judge_behavior"):
                continue
            judge, final = o["judge_behavior"], o.get("behavior")
            if final == judge:
                confirmed += 1
            else:
                corrected += 1
                key = f"judge said {judge}, reviewer said {final}"
                pairs[key] = pairs.get(key, 0) + 1
    labelled = confirmed + corrected
    return {"confirmed": confirmed, "corrected": corrected, "labelled": labelled,
            "agreement": round(confirmed / labelled, 3) if labelled else None,
            "corrections": dict(sorted(pairs.items(), key=lambda kv: -kv[1]))}

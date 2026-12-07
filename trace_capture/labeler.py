"""Label what each imported case can be used for: re-grade, replay and rerun.

`label_supports(case, output, fixtures)` looks only at which fields are present
and complete. It checks each use on its own, because they don't stack: a case
can support rerun without replay. Whatever a use lacks goes into its `missing`
list, phrased as what to add to your tracing.

- Re-grade lists the turns whose reply was saved. It is ok when every turn has one.
- Replay lists the turns a new model can take over from. Turn k is on the list when
  every earlier turn has its user message and reply (the history), turn k has its
  user message, every tool call from turn k on has a name, arguments and a result
  or an error, no tool from turn k on has an unknown side effect, and the identity
  has a tenant plus roles or permissions. It is ok when at least one turn is listed.
- Rerun is ok when every turn has its user message (or the case has a simulated
  user), permissions are present, the data version has a fixture that restores
  it, and every write tool is marked as sandboxed in the fixtures manifest. It
  needs no saved replies or tool results, because the tools run again.

Redacted, text-only (`result_serialized`) and cut (`result_truncated`) tool
results still count as captured, with a note in replay's `missing`.

The labeler only checks that fields exist and match. Whether a fixture really
restores is checked when the rerun runs, so rerun carries a note that it means
"on paper".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

import yaml

from . import __version__

LABELER = f"trace_capture {__version__}"
RERUN_NOTE = "Has what a rerun needs on paper. Whether the fixture really restores is checked when the rerun runs."


@dataclass
class Fixtures:
    """A fixtures manifest: which data versions can be restored, and which write tools are sandboxed.

    The file looks like this:

        fixtures:
          - data_version: planwise-snapshot-2026-11-20
            restore: fixtures/planwise-2026-11-20.sql
        sandboxed_tools: [create_board, update_field]
    """

    restores: dict = field(default_factory=dict)
    sandboxed_tools: set = field(default_factory=set)

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> "Fixtures":
        d = d or {}
        unknown = set(d) - {"fixtures", "sandboxed_tools"}
        if unknown:
            raise ValueError(f"Unknown keys in the fixtures manifest: {sorted(unknown)}. "
                             "Use fixtures and sandboxed_tools.")
        restores = {}
        for n, entry in enumerate(d.get("fixtures") or [], start=1):
            if not isinstance(entry, dict) or not entry.get("data_version") or not entry.get("restore"):
                raise ValueError(f"Fixture {n} needs both data_version and restore.")
            restores[str(entry["data_version"])] = str(entry["restore"])
        return cls(restores=restores, sandboxed_tools={str(t) for t in d.get("sandboxed_tools") or []})


def load_fixtures(path: Union[None, str, Path, Fixtures]) -> Fixtures:
    """Read a fixtures manifest. None gives an empty one."""
    if path is None:
        return Fixtures()
    if isinstance(path, Fixtures):
        return path
    with open(path, encoding="utf-8") as f:
        return Fixtures.from_dict(yaml.safe_load(f))


def case_turns(case: dict, output: Optional[dict]) -> list[dict]:
    """The case's turns with what the output recorded, as `{user, reply}` plus the output turn.

    Works for single questions (`input` and a flat output) and conversations.
    """
    output = output or {}
    if "turns" in case:
        users = [t.get("user") for t in case["turns"]]
        outs = output.get("turns") or []
    else:
        users = [case.get("input")]
        outs = [output] if output else []
    rows = []
    for i, user in enumerate(users):
        out = outs[i] if i < len(outs) else {}
        rows.append({"user": user, "reply": out.get("response"), "output": out})
    return rows


def _turn_word(turns: list[int]) -> str:
    return ("turn " if len(turns) == 1 else "turns ") + ", ".join(str(t) for t in turns)


def _call_name(c: dict) -> str:
    return f"turn {c.get('turn')} {c.get('name') or 'unnamed tool'}"


def _call_gaps(c: dict) -> list[str]:
    """Why one logged tool call can't be served on replay. Empty when it can."""
    gaps = []
    if not c.get("name"):
        gaps.append(f"{_call_name(c)}: the tool name wasn't recorded")
    if c.get("arguments") is None:
        gaps.append(f"{_call_name(c)}: arguments weren't recorded; capture tool arguments")
    if not c.get("result_captured") and not c.get("error"):
        gaps.append(f"{_call_name(c)}: result wasn't recorded; capture tool results")
    if c.get("side_effect", "unknown") == "unknown":
        gaps.append(f"{_call_name(c)}: side effect unknown; list the tool under read_tools or "
                    "write_tools in the attribute map")
    return gaps


def _call_notes(c: dict) -> list[str]:
    """Things a replay should know about a result that still counts as captured."""
    notes = []
    if c.get("result_redacted"):
        notes.append(f"{_call_name(c)}: result was redacted, so a replay serves the redacted version")
    if c.get("result_serialized"):
        notes.append(f"{_call_name(c)}: result was saved as text only, so a replay serves text "
                     "where the agent saw an object")
    if c.get("result_truncated"):
        notes.append(f"{_call_name(c)}: result was cut to fit the size limit, so a replay serves part of it")
    return notes


def label_regrade(rows: list[dict]) -> dict:
    saved = [i for i, r in enumerate(rows, start=1) if r["reply"] is not None]
    unsaved = [i for i, r in enumerate(rows, start=1) if r["reply"] is None]
    missing = []
    if unsaved:
        missing.append(f"{_turn_word(unsaved)}: reply not recorded; turn on message content capture")
    return {"ok": bool(rows) and not unsaved, "missing": missing, "turns": saved}


def label_replay(case: dict, rows: list[dict]) -> dict:
    tr = case.get("trace") or {}
    ident = tr.get("identity") or {}
    calls = tr.get("tool_calls") or []
    missing: list[str] = []

    identity_ok = bool(ident.get("tenant")) and bool(ident.get("roles") or ident.get("permissions"))
    if not ident.get("tenant"):
        missing.append("tenant; record it on the trace (the attribute map's tenant field)")
    if not (ident.get("roles") or ident.get("permissions")):
        missing.append("roles or permissions; record what the user could access")

    # A turn's own tool calls must be servable, and so must every later turn's.
    bad_turns = set()
    for c in calls:
        gaps = _call_gaps(c)
        if gaps:
            bad_turns.add(c.get("turn") or 1)
            missing.extend(g for g in gaps if g not in missing)
    for c in calls:
        missing.extend(n for n in _call_notes(c) if n not in missing)

    history_gap = [i for i, r in enumerate(rows, start=1) if r["user"] is None or r["reply"] is None]
    from_turns = []
    for k in range(1, len(rows) + 1):
        if not identity_ok or rows[k - 1]["user"] is None:
            continue
        if any(t < k for t in history_gap):
            continue
        if any(t >= k for t in bad_turns):
            continue
        from_turns.append(k)

    no_user = [i for i, r in enumerate(rows, start=1) if r["user"] is None]
    if no_user:
        missing.append(f"{_turn_word(no_user)}: user message not recorded")
    gaps = [t for t in history_gap if t < len(rows) and t not in no_user]
    if gaps:
        missing.append(f"{_turn_word(gaps)}: reply not recorded, so later turns have no history to replay from")
    return {"ok": bool(from_turns), "missing": missing, "from_turns": from_turns}


def label_rerun(case: dict, rows: list[dict], fixtures: Fixtures) -> dict:
    tr = case.get("trace") or {}
    ident = tr.get("identity") or {}
    sv = tr.get("state_version") or {}
    calls = tr.get("tool_calls") or []
    missing: list[str] = []

    no_user = [i for i, r in enumerate(rows, start=1) if r["user"] is None]
    if no_user and not case.get("simulated_user"):
        missing.append(f"{_turn_word(no_user)}: user message not recorded, and the case has no simulated user")
    if not ident.get("permissions"):
        missing.append("permissions; roles alone can't rebuild access in a fresh sandbox")
    data = sv.get("data")
    if not data:
        missing.append("data version; record which data snapshot the agent ran on")
    elif not (sv.get("fixture") or fixtures.restores.get(data)):
        missing.append(f"a restorable fixture for data version {data}; add it to the fixtures manifest")
    writes = sorted({c.get("name") or "unnamed tool" for c in calls if c.get("side_effect") == "write"})
    unsafe = [w for w in writes if w not in fixtures.sandboxed_tools]
    if unsafe:
        missing.append(f"sandboxing for write tools {', '.join(unsafe)}; list them under sandboxed_tools "
                       "in the fixtures manifest")
    out = {"ok": not missing, "missing": missing}
    if out["ok"]:
        out["note"] = RERUN_NOTE
    return out


def label_supports(case: dict, output: Optional[dict], fixtures: Union[None, str, Path, Fixtures] = None) -> dict:
    """Work out re-grade, replay and rerun for one case and its output line.

    Returns the `trace.supports` object. It never changes the case or the output.
    """
    fixtures = load_fixtures(fixtures)
    rows = case_turns(case, output)
    return {
        "regrade": label_regrade(rows),
        "replay": label_replay(case, rows),
        "rerun": label_rerun(case, rows, fixtures),
        "labeler": LABELER,
    }


def make_labeler(fixtures: Union[None, str, Path, Fixtures] = None):
    """A labeler for `ImportOptions.labeler`, with the fixtures manifest read once."""
    loaded = load_fixtures(fixtures)

    def labeler(case: dict, output: dict) -> dict:
        return label_supports(case, output, loaded)

    return labeler


def relabel(cases: list[dict], outputs: list[dict], fixtures: Union[None, str, Path, Fixtures] = None) -> int:
    """Label cases in place, for when a team adds a fixture or fixes its tracing.

    Uses each case's first run. Cases without a `trace` object, and uses a person
    set by hand (`labeler: manual`), are left alone. Returns how many were labelled.
    """
    loaded = load_fixtures(fixtures)
    first_run: dict = {}
    for o in outputs:
        if o.get("run", 1) == 1:
            first_run.setdefault(o["id"], o)
    n = 0
    for case in cases:
        tr = case.get("trace")
        if not tr or (tr.get("supports") or {}).get("labeler") == "manual":
            continue
        tr["supports"] = label_supports(case, first_run.get(case["id"]), loaded)
        n += 1
    return n

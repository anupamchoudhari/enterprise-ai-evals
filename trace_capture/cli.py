"""The `evals` command: import traces as draft cases, label them, and run the behavior judge.

    evals import --from otel|langfuse|langsmith|recorder|auto SOURCE... --out traces/
    evals import --langfuse-session SESSION_ID --out traces/
    evals label traces/cases.jsonl --outputs traces/outputs.jsonl [--fixtures fixtures.yaml] [--prd eval-prd.yaml]
    evals judge-behavior traces/cases.jsonl --outputs traces/outputs.jsonl --judge-client mymodule:call_model
    evals judge-behavior traces/cases.jsonl --outputs traces/outputs.jsonl --report

Run `evals <command> --help` for every option. Also runs as `python -m trace_capture`.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Optional

from . import __version__
from .attr_map import load_attr_map
from .base import ImportOptions, ImportResult
from .behavior_judge import agreement_report, judge_all, load_prompt
from .convert import SALT_ENV
from .io import _rewrite, load_jsonl, restamp, untouched_drafts
from .labeler import load_fixtures, make_labeler, relabel
from .triage import BREAKS, load_import_rules, triage_all

FORMATS = ("otel", "langfuse", "langsmith", "recorder")


class CLIError(Exception):
    """A problem the person can fix, printed without a traceback."""


# Detecting the format

def _first_value(path: Path):
    """The file's JSON document, or its first line for JSON Lines. A file that is neither is an error."""
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as whole:
        try:
            return json.loads(text.splitlines()[0])
        except json.JSONDecodeError:
            raise CLIError(f"{path} isn't valid JSON or JSON Lines: {whole.msg} at line {whole.lineno}, "
                           f"column {whole.colno}. Fix the file or export it again.") from None


def _kind_of(value) -> Optional[str]:
    if isinstance(value, list):
        return _kind_of(value[0]) if value else None
    if not isinstance(value, dict):
        return None
    keys = set(value)
    if "resourceSpans" in keys:
        return "otel"
    if "recorder_format" in keys:
        return "recorder"
    if keys & {"run_type", "child_runs", "dotted_order", "parent_run_id"}:
        return "langsmith"
    if "runs" in keys:
        return _kind_of(value["runs"])
    if "observations" in keys or ("traceId" in keys and keys & {"type", "startTime", "traceName"}):
        return "langfuse"
    if "data" in keys:
        return _kind_of(value["data"])
    return None


def detect_format(source: Path) -> str:
    """Work out which importer reads `source` from the top-level keys of its first JSON file."""
    files = [source] if source.is_file() else sorted(
        p for p in source.rglob("*") if p.is_file() and p.suffix in (".json", ".jsonl"))
    for f in files:
        kind = _kind_of(_first_value(f))
        if kind:
            return kind
    raise CLIError(f"Couldn't tell which tool {source} came from. Pass --from with one of {', '.join(FORMATS)}.")


def make_importer(kind: str, attr_map=None):
    if kind == "otel":
        from .importers.otel import OtelImporter
        return OtelImporter(attr_map)
    if kind == "langfuse":
        from .importers.langfuse import LangfuseImporter
        return LangfuseImporter(attr_map)
    if kind == "langsmith":
        from .importers.langsmith import LangSmithImporter
        return LangSmithImporter(attr_map)
    if kind == "recorder":
        from .importers.recorder import RecorderImporter
        return RecorderImporter()
    raise CLIError(f"Unknown format {kind!r}. Use one of {', '.join(FORMATS)} or auto.")


def load_function(spec: str):
    """Import `module:function`. The current folder is on the path, so a team's own module works."""
    if ":" not in spec:
        raise CLIError(f"Expected module:function, got {spec!r}")
    mod, _, name = spec.partition(":")
    if "" not in sys.path:
        sys.path.insert(0, "")
    try:
        return getattr(importlib.import_module(mod), name)
    except (ImportError, AttributeError) as e:
        raise CLIError(f"Couldn't load {spec}: {e}") from None


# Summaries

def _plural(n: int, word: str, many: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def uses_summary(cases: list[dict]) -> list[str]:
    labelled = [c for c in cases if (c.get("trace") or {}).get("supports")]
    n = len(labelled)
    if not n:
        return []
    def ok(use):
        return [c for c in labelled if c["trace"]["supports"][use]["ok"]]
    regrade, replay, rerun = ok("regrade"), ok("replay"), ok("rerun")
    later = [c for c in replay if 1 not in (c["trace"]["supports"]["replay"].get("from_turns") or [])]
    gaps: dict = {}
    for c in labelled:
        for m in c["trace"]["supports"]["rerun"]["missing"]:
            key = m.split(";")[0].split(" for data version")[0]
            gaps[key] = gaps.get(key, 0) + 1
    top = max(gaps.items(), key=lambda kv: kv[1]) if gaps else None
    lines = [f"What you can do with them (each is a yes or no per case, so these don't add up to {n})",
             f"  Re-grade   {len(regrade):>4} of {n}"]
    replay_line = f"  Replay     {len(replay):>4} of {n}"
    if later:
        replay_line += f"   {len(later)} of them only from a later turn"
    lines.append(replay_line)
    rerun_line = f"  Rerun      {len(rerun):>4} of {n}"
    if top:
        rerun_line += f"   most common gap: {top[0]} ({top[1]})"
    lines.append(rerun_line)
    return lines


def triage_summary(cases: list[dict]) -> list[str]:
    tri = [c["trace"]["triage"] for c in cases if (c.get("trace") or {}).get("triage")]
    if not tri:
        return []
    breaks = sum(1 for t in tri if t["verdict"] == BREAKS)
    return ["Suggested verdicts from today's pass bars",
            f"  Breaks a hard rule      {breaks:>4}   keep as regression cases",
            f"  Passes the code checks  {len(tri) - breaks:>4}   read these; a judge or a person still checks the answer"]


def import_summary(result: ImportResult, counts: Optional[dict], out: Path, judged: Optional[dict]) -> str:
    cases = result.cases
    singles = sum(1 for c in cases if "turns" not in c)
    convs = [c for c in cases if "turns" in c]
    turns = sum(len(c["turns"]) for c in convs)
    lines = [f"Read {_plural(result.traces_read, 'trace')}. They became {_plural(len(cases), 'case')} "
             f"({_plural(singles, 'single question')}, {_plural(turns, 'turn')} joined into "
             f"{_plural(len(convs), 'conversation')})."]
    if result.skipped:
        look = sum(1 for s in result.skipped if s["reason"] in ("agent_errored", "cut_off"))
        gap = sum(1 for s in result.skipped if s["reason"] == "reply_not_recorded")
        other = len(result.skipped) - look - gap
        parts = []
        if look:
            parts.append(f"{look} errored or cut off (look at these)")
        if gap:
            parts.append(f"{gap} reply not recorded")
        if other:
            parts.append(f"{other} with no user message")
        lines.append(f"{len(result.skipped)} skipped, saved to skipped.jsonl: " + ", ".join(parts))
    if counts:
        bits = [f"{counts['cases']} new"]
        if counts["replaced"]:
            bits.append(f"{counts['replaced']} drafts updated because their trace changed")
        if counts["unchanged"]:
            bits.append(f"{counts['unchanged']} unchanged")
        if counts["kept_reviewed"]:
            bits.append(f"{counts['kept_reviewed']} already reviewed and kept")
        lines.append(f"Written to {out}/: " + ", ".join(bits) + ".")
    lines += uses_summary(cases)
    lines += triage_summary(cases)
    if judged is None:
        lines.append("Behavior: not judged, so the behavior check can't run until a person labels what the AI "
                     "did on each turn (or run evals judge-behavior).")
    else:
        lines.append(f"Behavior judge: {judged['judged']} turns labelled"
                     + (f", {judged['failed']} it couldn't read" if judged["failed"] else "") + ".")
    for w in result.warnings:
        lines.append(f"Note: {w}")
    lines.append(f"Next: open {out}/cases.jsonl, check the behavior on each turn and set expected_behavior, then run")
    lines.append(f"  python scripts/run_code_graders.py --prd eval-prd.yaml --golden {out}/cases.jsonl "
                 f"--outputs {out}/outputs.jsonl")
    return "\n".join(lines)


# Commands

def _redactor(spec: Optional[str]):
    from .convert import default_redact
    if spec is None:
        return default_redact
    if spec.lower() == "none":
        return None
    return load_function(spec)


def cmd_import(args) -> int:
    if not os.environ.get(SALT_ENV) and not args.allow_unsalted:
        raise CLIError(f"Set {SALT_ENV} to a long random string before importing. User ids are hashed, and "
                       "a hash without a salt can be matched back to known ids. Pass --allow-unsalted "
                       "to import anyway, for example on synthetic traces.")
    attr_map = load_attr_map(args.attr_map) if args.attr_map else None
    options = ImportOptions(tenant=args.tenant, persona=args.persona, slice=args.slice, group_by=args.group_by,
                            redact=_redactor(args.redact), keep_user_id=args.keep_user_id,
                            fixtures=args.fixtures, labeler=make_labeler(args.fixtures))
    pull = args.langfuse_trace or args.langfuse_session
    if pull and args.source:
        raise CLIError("Pass either files to read or --langfuse-trace / --langfuse-session, not both.")
    if pull:
        result = make_importer("langfuse", attr_map).pull(
            trace_id=args.langfuse_trace, session_id=args.langfuse_session, options=options)
    else:
        if not args.source:
            raise CLIError("Give at least one export file or folder to import.")
        sources = [Path(s) for s in args.source]
        for s in sources:
            if not s.exists():
                raise CLIError(f"{s} doesn't exist.")
        kinds = {detect_format(s) for s in sources} if args.format == "auto" else {args.format}
        if len(kinds) > 1:
            raise CLIError(f"These sources come from different tools ({', '.join(sorted(kinds))}). "
                           "Import each tool's files separately.")
        result = make_importer(kinds.pop(), attr_map).run(sources, options)
    triage_all(result.cases, result.outputs, load_import_rules(args.prd))

    out = Path(args.out)
    counts, judged = None, None
    if not args.dry_run:
        counts = result.write(out)
        if args.judge:
            judged = _judge_files(out / "cases.jsonl", out / "outputs.jsonl", args.judge_client,
                                  args.judge_prompt, only_missing=True)
    print(import_summary(result, counts, out, judged))
    if args.dry_run:
        print("Dry run: nothing was written.")
    return 0


def _judge_files(cases_path: Path, outputs_path: Path, client_spec: Optional[str], prompt: Optional[str],
                 only_missing: bool = False) -> dict:
    if not client_spec:
        raise CLIError("The behavior judge needs a model: pass --judge-client module:function, a function "
                       "that takes the prompt text and returns the model's reply.")
    client = load_function(client_spec)
    cases, outputs = load_jsonl(cases_path), load_jsonl(outputs_path)
    judged = judge_all(cases, outputs, client, load_prompt(Path(prompt) if prompt else None), only_missing)
    _rewrite(outputs_path, outputs)
    for e in judged["errors"][:5]:
        print(f"Judge: {e}", file=sys.stderr)
    return judged


def cmd_label(args) -> int:
    cases_path = Path(args.cases)
    outputs_path = Path(args.outputs) if args.outputs else cases_path.with_name("outputs.jsonl")
    cases = load_jsonl(cases_path)
    outputs = load_jsonl(outputs_path) if outputs_path.exists() else []
    untouched = untouched_drafts(cases, outputs)
    n = relabel(cases, outputs, load_fixtures(args.fixtures))
    if args.prd:
        triage_all(cases, outputs, load_import_rules(args.prd))
    # The tool changed these drafts itself, so a later re-import shouldn't read them as edited by a person.
    restamp(cases, outputs, untouched)
    _rewrite(cases_path, cases)
    print(f"Labelled {_plural(n, 'case')} in {cases_path}.")
    for line in uses_summary(cases) + triage_summary(cases):
        print(line)
    return 0


def cmd_judge(args) -> int:
    cases_path = Path(args.cases)
    outputs_path = Path(args.outputs) if args.outputs else cases_path.with_name("outputs.jsonl")
    if args.report:
        r = agreement_report(load_jsonl(cases_path), load_jsonl(outputs_path))
        if not r["labelled"]:
            print("No reviewed turns with a judge call yet. Review some drafts first.")
            return 0
        print(f"Reviewed turns with a judge call: {r['labelled']}")
        print(f"  Confirmed  {r['confirmed']}")
        print(f"  Corrected  {r['corrected']}")
        print(f"Agreement: {r['agreement']:.0%}. Check this before you trust the judge in a pass bar.")
        for pair, n in r["corrections"].items():
            print(f"  {pair}: {n}")
        return 0
    judged = _judge_files(cases_path, outputs_path, args.judge_client, args.judge_prompt,
                          only_missing=not args.all)
    print(f"Behavior judge: {judged['judged']} turns labelled, {judged['kept']} kept, "
          f"{judged['no_reply']} with no reply, {judged['failed']} it couldn't read.")
    return 1 if judged["failed"] and not judged["judged"] else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evals", description="Turn agent traces into draft eval cases.")
    p.add_argument("--version", action="version", version=f"trace_capture {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    i = sub.add_parser("import", help="import traces as draft cases")
    i.add_argument("source", nargs="*", help="export files or folders")
    i.add_argument("--langfuse-trace", help="pull one trace from the Langfuse API instead of reading files")
    i.add_argument("--langfuse-session", help="pull one session from the Langfuse API instead of reading files")
    i.add_argument("--from", dest="format", default="auto", choices=FORMATS + ("auto",))
    i.add_argument("--out", required=True, help="folder for cases.jsonl, outputs.jsonl and skipped.jsonl")
    i.add_argument("--tenant", help="set this tenant on every case")
    i.add_argument("--persona", help="set this persona on every case")
    i.add_argument("--slice", default="imported")
    i.add_argument("--attr-map", help="YAML attribute map (where identity and versions live in your traces)")
    i.add_argument("--fixtures", help="YAML fixtures manifest (restorable data versions, sandboxed tools)")
    i.add_argument("--prd", help="eval-prd.yaml whose import_rules give each draft a suggested verdict")
    i.add_argument("--group-by", default="conversation", choices=("conversation", "trace"))
    i.add_argument("--redact", help="module:function run on all text before it is written, or none")
    i.add_argument("--keep-user-id", action="store_true", help="keep raw user ids next to their hash")
    i.add_argument("--allow-unsalted", action="store_true",
                   help=f"import without {SALT_ENV}; user id hashes can then be matched back to known ids")
    i.add_argument("--judge", choices=("behavior",), help="run the behavior judge after importing")
    i.add_argument("--judge-client", help="module:function that takes a prompt and returns the model's reply")
    i.add_argument("--judge-prompt", help="your own judge prompt (Markdown with a ```text block, or plain text)")
    i.add_argument("--dry-run", action="store_true", help="print the summary without writing files")
    i.set_defaults(func=cmd_import)

    lab = sub.add_parser("label", help="label existing cases again, after adding fixtures or fixing tracing")
    lab.add_argument("cases")
    lab.add_argument("--outputs", help="defaults to outputs.jsonl next to the cases")
    lab.add_argument("--fixtures")
    lab.add_argument("--prd", help="check import_rules again; without it the suggested verdicts stay as they are")
    lab.set_defaults(func=cmd_label)

    j = sub.add_parser("judge-behavior", help="say what the AI did on each turn, or report agreement")
    j.add_argument("cases")
    j.add_argument("--outputs", help="defaults to outputs.jsonl next to the cases")
    j.add_argument("--judge-client")
    j.add_argument("--judge-prompt")
    j.add_argument("--all", action="store_true", help="judge again turns the judge already labelled")
    j.add_argument("--report", action="store_true", help="agreement between the judge and reviewers")
    j.set_defaults(func=cmd_judge)
    return p


def main(argv: Optional[list] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (CLIError, ValueError, OSError, RuntimeError) as e:
        print(f"evals: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

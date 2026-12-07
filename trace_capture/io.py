"""Shared JSONL helpers for cases, outputs and skipped traces."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable, Iterable, Union

PathLike = Union[str, Path]


def load_jsonl(path: PathLike) -> list[dict]:
    """Read one JSON object per line. Blank lines are skipped. A bad line names the file and line."""
    rows = []
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise ValueError(f"{path}, line {n}: not valid JSON ({e.msg})") from None
    return rows


def by_id(row: dict):
    return row["id"]


def by_id_and_run(row: dict):
    return (row["id"], row.get("run", 1))


def write_jsonl(path: PathLike, rows: Iterable[dict], key: Callable[[dict], object] = by_id) -> int:
    """Append rows whose key isn't in the file yet. Returns how many were added.

    Importing the same export twice adds nothing, because case ids are stable.
    """
    path = Path(path)
    seen = set()
    if path.exists():
        seen = {key(r) for r in load_jsonl(path)}
    added = 0
    with open(path, "a", encoding="utf-8") as f:
        for row in rows:
            k = key(row)
            if k in seen:
                continue
            seen.add(k)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            added += 1
    return added


def _fingerprint(case: dict, outputs: list[dict]) -> str:
    """The case and its outputs as text, without the import date, importer version and stored hash."""
    case = json.loads(json.dumps(case))
    case.pop("added", None)
    origin = (case.get("trace") or {}).get("origin", {})
    origin.pop("importer", None)
    origin.pop("content_hash", None)
    outs = sorted((_without_judge(o) for o in outputs), key=lambda o: o.get("run", 1))
    return json.dumps([case, outs], sort_keys=True, ensure_ascii=False)


JUDGE_FIELDS = ("behavior", "behavior_source", "behavior_reason", "judge_behavior")


def _without_judge(output: dict) -> dict:
    """An output line without the behavior judge's own labels.

    The judge can label a replaced draft again, so its labels don't count as an
    edit. A label a person changed (`behavior_source: person`) still does.
    """
    def strip(turn: dict) -> dict:
        if turn.get("behavior_source") == "judge":
            return {k: v for k, v in turn.items() if k not in JUDGE_FIELDS}
        return turn
    out = strip(dict(output))
    if isinstance(out.get("turns"), list):
        out["turns"] = [strip(dict(t)) for t in out["turns"]]
    return out


def content_hash(case: dict, outputs: list[dict]) -> str:
    """A short hash of a case and its outputs, as the import produced them."""
    return "sha256:" + hashlib.sha256(_fingerprint(case, outputs).encode("utf-8")).hexdigest()[:16]


def _stamp(case: dict, outputs: list[dict]) -> dict:
    """Store the import's content hash on the case, so a later re-import can tell whether anyone edited it."""
    origin = case.setdefault("trace", {}).setdefault("origin", {})
    origin["content_hash"] = content_hash(case, outputs)
    return case


def untouched_drafts(cases: list[dict], outputs: list[dict]) -> set:
    """Ids of drafts that still match the content hash the import stored, so nobody has edited them."""
    outs: dict = {}
    for o in outputs:
        outs.setdefault(o["id"], []).append(o)
    ids = set()
    for case in cases:
        stored = ((case.get("trace") or {}).get("origin") or {}).get("content_hash")
        if case.get("review_status") == "draft" and stored and stored == content_hash(case, outs.get(case["id"], [])):
            ids.add(case["id"])
    return ids


def restamp(cases: list[dict], outputs: list[dict], ids: set) -> None:
    """Store a fresh content hash on these cases, after the tool itself changed them (for example `evals label`)."""
    outs: dict = {}
    for o in outputs:
        outs.setdefault(o["id"], []).append(o)
    for case in cases:
        if case["id"] in ids:
            _stamp(case, outs.get(case["id"], []))


def _rewrite(path: Path, rows: list[dict]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(path)


def merge_cases(cases_path: PathLike, outputs_path: PathLike, cases: Iterable[dict],
                outputs: Iterable[dict]) -> dict:
    """Merge imported cases and their outputs into existing files.

    Each case written gets `trace.origin.content_hash`, a hash of the case and
    its outputs as the import produced them. On a re-import:

    - A case with a new id is added, with its outputs.
    - A draft whose trace hasn't changed (same hash) is left alone, edits and all.
    - A draft whose trace changed is replaced, with its outputs, when nobody has
      edited it since the import (it still matches its stored hash). Its place
      in the file is kept.
    - A draft whose trace changed but that a person or a judge has edited is
      kept. Its id is returned in `kept_edited_ids` so the caller can warn.
    - A reviewed case (no `review_status`, or `reviewed`) is never touched.
      Its id is returned in `kept_reviewed_ids`.

    Returns counts: `cases` (added), `replaced`, `unchanged`, `kept_edited`,
    `kept_reviewed`, `outputs` (lines written for added or replaced cases),
    `kept_edited_ids` and `kept_reviewed_ids`.
    """
    cases_path, outputs_path = Path(cases_path), Path(outputs_path)
    old_cases = load_jsonl(cases_path) if cases_path.exists() else []
    old_outputs = load_jsonl(outputs_path) if outputs_path.exists() else []
    index = {c["id"]: i for i, c in enumerate(old_cases)}
    outs_by_id: dict = {}
    for o in old_outputs:
        outs_by_id.setdefault(o["id"], []).append(o)
    new_outs_by_id: dict = {}
    for o in outputs:
        new_outs_by_id.setdefault(o["id"], []).append(o)

    counts = {"cases": 0, "replaced": 0, "unchanged": 0, "kept_edited": 0, "kept_reviewed": 0, "outputs": 0,
              "kept_edited_ids": [], "kept_reviewed_ids": []}
    replaced_ids: set = set()
    seen: set = set()
    for case in cases:
        cid = case["id"]
        if cid in seen:
            continue
        seen.add(cid)
        new_outs = new_outs_by_id.get(cid, [])
        case = _stamp(case, new_outs)
        if cid not in index:
            index[cid] = len(old_cases)
            old_cases.append(case)
            outs_by_id[cid] = list(new_outs)
            counts["cases"] += 1
            counts["outputs"] += len(new_outs)
            continue
        existing = old_cases[index[cid]]
        if existing.get("review_status", "reviewed") != "draft":
            counts["kept_reviewed"] += 1
            counts["kept_reviewed_ids"].append(cid)
            continue
        old_outs = outs_by_id.get(cid, [])
        stored = ((existing.get("trace") or {}).get("origin") or {}).get("content_hash")
        now = content_hash(existing, old_outs)
        new = case["trace"]["origin"]["content_hash"]
        if new in (stored, now):
            # Same trace as last time (or as the file holds now): keep the file's version and its edits.
            counts["unchanged"] += 1
            continue
        if stored != now:
            # The trace changed, and someone edited this draft since it was imported
            # (or it predates stored hashes). Keep their work.
            counts["kept_edited"] += 1
            counts["kept_edited_ids"].append(cid)
            continue
        old_cases[index[cid]] = case
        outs_by_id[cid] = list(new_outs)
        replaced_ids.add(cid)
        counts["replaced"] += 1
        counts["outputs"] += len(new_outs)

    if counts["cases"] or counts["replaced"] or not cases_path.exists():
        _rewrite(cases_path, old_cases)
        # Outputs keep their file order; a replaced case's outputs take the place of its old ones.
        rows, placed = [], set()
        for o in old_outputs:
            if o["id"] in replaced_ids:
                if o["id"] not in placed:
                    rows.extend(outs_by_id[o["id"]])
                    placed.add(o["id"])
                continue
            rows.append(o)
        written = {o["id"] for o in old_outputs}
        for cid in outs_by_id:
            if cid not in written and cid not in placed:
                rows.extend(outs_by_id[cid])
        _rewrite(outputs_path, rows)
    return counts

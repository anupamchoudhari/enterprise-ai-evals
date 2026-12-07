"""Every importer's sample data, through import and the labeler, against both schemas.

For each case this pins the turns that can be re-graded, the turns a replay can
start from, whether a rerun has what it needs, and how many gaps each use lists.
A change to an importer or to the labeler rules that moves any of these shows up here.
"""
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from trace_capture import ImportOptions
from trace_capture.attr_map import load_attr_map
from trace_capture.cli import make_importer
from trace_capture.labeler import Fixtures, make_labeler

from test_recorder_roundtrip import record_conversation

ROOT = Path(__file__).resolve().parent.parent
F = ROOT / "tests/fixtures"
CASE = Draft202012Validator(json.loads((ROOT / "templates/golden-case.schema.json").read_text()))
OUTPUT = Draft202012Validator(json.loads((ROOT / "templates/system-output.schema.json").read_text()))

SOURCES = {
    "otel": ([F / "otel"], F / "otel/attr-map.yaml"),
    "langfuse": ([F / "langfuse/export_nested.json", F / "langfuse/session.json",
                  F / "langfuse/otel_via_langfuse.json", F / "langfuse/otel_content_on_observations.json"],
                 F / "langfuse/attr-map.yaml"),
    "langsmith": ([F / "langsmith/nested.json", F / "langsmith/thread.json", F / "langsmith/edge.jsonl"], None),
}

# (importer, conversation or trace id): (re-grade turns, replay from turns, rerun ok,
#                                        number of gaps listed for re-grade, replay, rerun)
EXPECTED = {
    ("otel", "conv-204"): ([2], [], False, (1, 3, 2)),          # content capture off on turn 1
    ("otel", "conv-118"): ([1, 2, 3], [1, 2, 3], False, (0, 1, 1)),  # redacted result noted; no fixture
    ("otel", "b15f6a7b8c9d4e0f1a2b3c4d5e6f7081"): ([1], [1], False, (0, 0, 3)),  # write tool not sandboxed
    ("otel", "7d10b3c291aa4c558f0e2b6f9a0c1d11"): ([1], [1], False, (0, 0, 1)),
    ("otel", "c25a6b7c8d9e4f0a1b2c3d4e5f607182"): ([1], [], False, (0, 1, 2)),  # no roles or permissions
    ("langfuse", "3a9c1e7d-0b52-4f6e-9a18-5c2d7e4f1b90"): ([1], [1], False, (0, 0, 1)),
    ("langfuse", "sess-77"): ([1, 2, 3], [2, 3], False, (0, 1, 2)),  # turn 1 tool result missing
    ("langfuse", "conv-310"): ([1], [1], False, (0, 0, 3)),
    ("langfuse", "sess-31"): ([1], [1], False, (0, 0, 3)),
    ("langsmith", "00000001-0000-4000-8000-000000000001"): ([1], [], False, (0, 1, 1)),  # side effect unknown
    ("langsmith", "conv-118"): ([1, 2, 3], [3], False, (0, 2, 1)),
    ("langsmith", "conv-200"): ([1], [], False, (0, 2, 2)),
    ("recorder", "conv-118"): ([1, 2, 3], [1, 2, 3], True, (0, 0, 0)),
}


def import_all(tmp_path, fixtures=None):
    results = {}
    for kind, (sources, amap) in SOURCES.items():
        importer = make_importer(kind, load_attr_map(amap) if amap else None)
        results[kind] = importer.run(sources, ImportOptions(salt="s", added="2026-12-07",
                                                            labeler=make_labeler(fixtures)))
    recorded = record_conversation(tmp_path / "recorded.jsonl")
    results["recorder"] = make_importer("recorder").run(
        recorded, ImportOptions(salt="s", added="2026-12-07", labeler=make_labeler(fixtures)))
    return results


def key(kind, case):
    origin = case["trace"]["origin"]
    return kind, origin.get("conversation_id") or origin["trace_id"]


@pytest.fixture(scope="module")
def imported(tmp_path_factory):
    return import_all(tmp_path_factory.mktemp("rec"))


def test_every_case_and_output_matches_the_schemas(imported):
    for kind, result in imported.items():
        assert result.cases, kind
        for case, out in zip(result.cases, result.outputs):
            assert [e.message for e in CASE.iter_errors(case)] == [], (kind, case["id"])
            assert [e.message for e in OUTPUT.iter_errors(out)] == [], (kind, case["id"])
        for skipped in result.skipped:
            assert skipped["reason"] and skipped["message"]


def test_labels_for_every_case(imported):
    seen = {}
    for kind, result in imported.items():
        for case in result.cases:
            s = case["trace"]["supports"]
            seen[key(kind, case)] = (s["regrade"]["turns"], s["replay"]["from_turns"], s["rerun"]["ok"],
                                     tuple(len(s[u]["missing"]) for u in ("regrade", "replay", "rerun")))
    assert seen == EXPECTED


def test_ok_and_missing_agree(imported):
    for result in imported.values():
        for case in result.cases:
            s = case["trace"]["supports"]
            assert s["regrade"]["ok"] == (not s["regrade"]["missing"])
            assert s["replay"]["ok"] == bool(s["replay"]["from_turns"])
            assert s["rerun"]["ok"] == (not s["rerun"]["missing"])


def test_a_fixtures_manifest_turns_rerun_on(tmp_path):
    fixtures = Fixtures(restores={"planwise-snapshot-2026-11-20": "fixtures/planwise.sql"})
    results = import_all(tmp_path, fixtures)
    [case] = [c for c in results["otel"].cases if key("otel", c) == ("otel", "conv-118")]
    assert case["trace"]["supports"]["rerun"]["ok"] is True

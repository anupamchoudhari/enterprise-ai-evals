import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from trace_capture.convert import ConvertOptions, convert
from trace_capture.model import Supports, UseSupport

ROOT = Path(__file__).resolve().parent.parent
CASE_SCHEMA = json.loads((ROOT / "templates/golden-case.schema.json").read_text())
OUTPUT_SCHEMA = json.loads((ROOT / "templates/system-output.schema.json").read_text())
EXAMPLES = [p for p in (ROOT / "examples").iterdir() if (p / "golden.jsonl").exists()]


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def errors(schema, obj):
    return [e.message for e in Draft202012Validator(schema).iter_errors(obj)]


def test_schemas_are_valid():
    Draft202012Validator.check_schema(CASE_SCHEMA)
    Draft202012Validator.check_schema(OUTPUT_SCHEMA)


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_existing_golden_cases_still_validate(example):
    for case in lines(example / "golden.jsonl"):
        assert errors(CASE_SCHEMA, case) == [], case["id"]


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_existing_outputs_validate(example):
    for out in lines(example / "sample_outputs.jsonl"):
        assert errors(OUTPUT_SCHEMA, out) == [], out["id"]


def test_draft_single_question_validates_without_expected_behavior():
    case = {"id": "x1", "slice": "imported", "review_status": "draft", "input": "How do I export a board?",
            "user_context": {"persona": "member", "tenant": "brightpath"}}
    assert errors(CASE_SCHEMA, case) == []


def test_reviewed_single_question_still_needs_expected_behavior():
    for status in ("reviewed", None):
        case = {"id": "x1", "slice": "imported", "input": "How do I export a board?",
                "user_context": {"persona": "member", "tenant": "brightpath"}}
        if status:
            case["review_status"] = status
        assert errors(CASE_SCHEMA, case), status


def test_converted_cases_and_outputs_validate(harbor_leak, single_question):
    for trace, cid in ((harbor_leak, "otel-conv-118"), (single_question, "langfuse-7d10b3c2")):
        case, output = convert(trace, cid, ConvertOptions(added="2026-11-27"))
        assert errors(CASE_SCHEMA, case) == []
        assert errors(OUTPUT_SCHEMA, output) == []


def test_supports_block_validates_and_rejects_a_level(harbor_leak):
    harbor_leak.supports = Supports(
        regrade=UseSupport(ok=True, turns=[1, 2, 3]),
        replay=UseSupport(ok=True, from_turns=[1, 2, 3]),
        rerun=UseSupport(ok=False, missing=["no restorable fixture for data version planwise-snapshot-2026-11-20"]),
        labeler="trace_capture 0.1.0",
    )
    case, _ = convert(harbor_leak, "otel-conv-118", ConvertOptions(added="2026-11-27"))
    assert errors(CASE_SCHEMA, case) == []
    assert case["trace"]["supports"]["replay"]["from_turns"] == [1, 2, 3]

    case["trace"]["supports"]["rerun"] = {"ok": False}  # each use needs its own missing list
    assert errors(CASE_SCHEMA, case)


def test_tool_call_side_effect_is_checked(harbor_leak):
    case, _ = convert(harbor_leak, "otel-conv-118")
    case["trace"]["tool_calls"][0]["side_effect"] = "maybe"
    assert errors(CASE_SCHEMA, case)

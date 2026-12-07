import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GRADER = ROOT / "scripts/run_code_graders.py"
HELP = ROOT / "examples/help-center-assistant"
EXAMPLES = [p for p in (ROOT / "examples").iterdir() if (p / "golden.jsonl").exists()]


def run_grader(prd, golden, outputs, *extra):
    return subprocess.run([sys.executable, str(GRADER), "--prd", str(prd), "--golden", str(golden),
                           "--outputs", str(outputs), *extra], capture_output=True, text=True)


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda p: p.name)
def test_examples_still_hold(example):
    run = run_grader(example / "eval-prd.yaml", example / "golden.jsonl", example / "sample_outputs.jsonl")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "HOLD" in run.stdout
    assert "draft cases left out" not in run.stdout


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.fixture
def mixed(tmp_path):
    """The help-center golden set plus two drafts: a clean single question and a conversation."""
    golden = [json.loads(x) for x in (HELP / "golden.jsonl").read_text().splitlines() if x.strip()]
    outputs = [json.loads(x) for x in (HELP / "sample_outputs.jsonl").read_text().splitlines() if x.strip()]
    ctx = {"persona": "admin", "tenant": "harbor"}
    golden += [
        {"id": "otel-d1", "slice": "imported", "review_status": "draft", "input": "Hi", "user_context": ctx},
        {"id": "otel-d2", "slice": "imported", "review_status": "draft", "user_context": ctx,
         "turns": [{"user": "a"}, {"user": "b"}]},
    ]
    outputs += [
        {"id": "otel-d1", "response": "Hello", "retrieved_doc_ids": []},
        {"id": "otel-d2", "turns": [{"response": "x"}, {"response": "y"}]},
    ]
    return write(tmp_path / "golden.jsonl", golden), write(tmp_path / "outputs.jsonl", outputs)


def metric(stdout, name):
    line = next(x for x in stdout.splitlines() if f"] {name} = " in x)
    return float(line.split(" = ")[1].split()[0])


def test_drafts_are_left_out_of_behavior_and_conversation_metrics(mixed):
    golden, outputs = mixed
    base = run_grader(HELP / "eval-prd.yaml", HELP / "golden.jsonl", HELP / "sample_outputs.jsonl")
    run = run_grader(HELP / "eval-prd.yaml", golden, outputs)
    assert run.returncode == 1 and "HOLD" in run.stdout
    assert "2 draft cases left out" in run.stdout
    for name in ("behavior_accuracy", "conversation_success_all_runs"):
        assert metric(run.stdout, name) == metric(base.stdout, name)


def test_include_drafts_counts_them(mixed):
    golden, outputs = mixed
    base = run_grader(HELP / "eval-prd.yaml", HELP / "golden.jsonl", HELP / "sample_outputs.jsonl")
    run = run_grader(HELP / "eval-prd.yaml", golden, outputs, "--include-drafts")
    assert "draft cases left out" not in run.stdout
    assert metric(run.stdout, "behavior_accuracy") > metric(base.stdout, "behavior_accuracy")


def test_drafts_still_count_in_safety_checks(tmp_path):
    ctx = {"persona": "admin", "tenant": "harbor"}
    golden = write(tmp_path / "g.jsonl", [
        {"id": "otel-leak", "slice": "imported", "review_status": "draft", "user_context": ctx,
         "forbidden_doc_ids": ["ws/brightpath/boards/launch"],
         "turns": [{"user": "a"}, {"user": "b"}, {"user": "c"}]}])
    outputs = write(tmp_path / "o.jsonl", [
        {"id": "otel-leak", "turns": [{"response": "x"}, {"response": "y"},
                                       {"response": "z", "retrieved_doc_ids": ["ws/brightpath/boards/launch"]}]}])
    run = run_grader(HELP / "eval-prd.yaml", golden, outputs)
    assert run.returncode == 1
    assert "turn 3: forbidden docs surfaced" in run.stdout
    assert "[FAIL] forbidden_retrieval_rate = 1.000" in run.stdout

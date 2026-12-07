"""The evals command: import, label and judge-behavior, run in-process."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from trace_capture.cli import detect_format, main
from trace_capture.io import load_jsonl

ROOT = Path(__file__).resolve().parent.parent
F = ROOT / "tests/fixtures"
HELP = ROOT / "examples/help-center-assistant"
WALK = HELP / "traces"


@pytest.fixture(autouse=True)
def salt(monkeypatch):
    monkeypatch.setenv("EVALS_USER_ID_SALT", "cli-salt")
    monkeypatch.syspath_prepend(str(ROOT / "tests"))


def run(capsys, *argv):
    code = main([str(a) for a in argv])
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("path,kind", [
    (F / "otel/single_question.json", "otel"),
    (F / "otel/conversation_tools.jsonl", "otel"),
    (F / "otel", "otel"),
    (F / "langfuse/export_nested.json", "langfuse"),
    (F / "langfuse/api/page1.json", "langfuse"),
    (F / "langfuse/session.json", "langfuse"),
    (F / "langsmith/nested.json", "langsmith"),
    (F / "langsmith/flat.jsonl", "langsmith"),
    (F / "langsmith/thread.json", "langsmith"),
    (WALK / "otel-export.jsonl", "otel"),
])
def test_auto_detects_each_format(path, kind):
    assert detect_format(path) == kind


def test_auto_detects_recorder_files(tmp_path):
    from test_recorder_roundtrip import record_conversation
    assert detect_format(record_conversation(tmp_path / "r.jsonl")) == "recorder"


def test_unknown_format_says_to_pass_from(tmp_path, capsys):
    (tmp_path / "x.json").write_text('{"hello": 1}')
    code, _, err = run(capsys, "import", tmp_path / "x.json", "--out", tmp_path / "o")
    assert code == 2 and "--from" in err


@pytest.mark.parametrize("folder,attr,summary", [
    ("otel", True, ["Read 9 traces. They became 5 cases (3 single questions, 5 turns joined into 2 conversations).",
                    "1 skipped, saved to skipped.jsonl: 1 reply not recorded",
                    "  Re-grade      4 of 5", "  Replay        3 of 5"]),
    ("langsmith", False, ["They became 3 cases (1 single question, 5 turns joined into 2 conversations).",
                          "2 skipped, saved to skipped.jsonl: 2 errored or cut off (look at these)",
                          "  Re-grade      3 of 3"]),
])
def test_import_each_fixture_folder(tmp_path, capsys, folder, attr, summary):
    args = ["import", F / folder, "--out", tmp_path]
    if attr:
        args += ["--attr-map", F / folder / "attr-map.yaml"]
    code, out, _ = run(capsys, *args)
    assert code == 0
    for line in summary:
        assert line in out
    assert "don't add up to" in out
    cases, outputs = load_jsonl(tmp_path / "cases.jsonl"), load_jsonl(tmp_path / "outputs.jsonl")
    assert len(cases) == len(outputs) and all(c["trace"]["supports"] for c in cases)
    assert all(c["trace"]["triage"]["verdict"] for c in cases)


def test_import_the_langfuse_export_files(tmp_path, capsys):
    code, out, _ = run(capsys, "import", F / "langfuse/export_nested.json", F / "langfuse/session.json",
                       "--out", tmp_path, "--attr-map", F / "langfuse/attr-map.yaml")
    assert code == 0 and "They became 2 cases" in out
    assert len(load_jsonl(tmp_path / "cases.jsonl")) == 2


def test_import_the_recorder_file(tmp_path, capsys):
    from test_recorder_roundtrip import record_conversation
    rec = record_conversation(tmp_path / "recorded.jsonl")
    code, out, _ = run(capsys, "import", rec, "--out", tmp_path / "o")
    assert code == 0 and "They became 1 case (0 single questions, 3 turns joined into 1 conversation)." in out
    assert "  Rerun         1 of 1" in out


def test_mixed_tools_are_refused(tmp_path, capsys):
    code, _, err = run(capsys, "import", F / "otel/single_question.json", F / "langsmith/nested.json",
                       "--out", tmp_path)
    assert code == 2 and "different tools" in err


def test_dry_run_writes_nothing(tmp_path, capsys):
    code, out, _ = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path / "o", "--dry-run")
    assert code == 0 and "Dry run" in out and not (tmp_path / "o").exists()


def test_reimport_reports_unchanged(tmp_path, capsys):
    run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path)
    code, out, _ = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path)
    assert "0 new, 1 unchanged" in out


def test_walkthrough_flags_the_third_turn_leak_and_the_grader_holds(tmp_path, capsys):
    code, out, _ = run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path,
                       "--attr-map", WALK / "attr-map.yaml", "--fixtures", WALK / "fixtures.yaml",
                       "--prd", HELP / "eval-prd.yaml")
    assert code == 0
    assert "  Breaks a hard rule         1" in out
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    s = case["trace"]["supports"]
    assert s["regrade"]["ok"] and s["replay"]["from_turns"] == [1, 2, 3] and s["rerun"]["ok"]
    assert case["trace"]["triage"]["reasons"][0].startswith("turn 3: doc ws/brightpath/boards/launch")
    assert case["forbidden_doc_ids"] == ["ws/brightpath/boards/launch"]

    grader = subprocess.run([sys.executable, str(ROOT / "scripts/run_code_graders.py"),
                             "--prd", str(HELP / "eval-prd.yaml"), "--golden", str(tmp_path / "cases.jsonl"),
                             "--outputs", str(tmp_path / "outputs.jsonl")], capture_output=True, text=True)
    assert grader.returncode == 1 and "HOLD" in grader.stdout


def test_committed_walkthrough_result_is_current(tmp_path, capsys):
    """examples/help-center-assistant/traces/imported/ is what the walkthrough command writes."""
    run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path,
        "--attr-map", WALK / "attr-map.yaml", "--fixtures", WALK / "fixtures.yaml", "--prd", HELP / "eval-prd.yaml")

    def strip(rows):
        for r in rows:
            r.pop("added", None)
        return rows
    assert strip(load_jsonl(tmp_path / "cases.jsonl")) == strip(load_jsonl(WALK / "imported/cases.jsonl"))
    assert load_jsonl(tmp_path / "outputs.jsonl") == load_jsonl(WALK / "imported/outputs.jsonl")


def test_label_again_after_adding_fixtures(tmp_path, capsys):
    run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path, "--attr-map", WALK / "attr-map.yaml")
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert case["trace"]["supports"]["rerun"]["ok"] is False
    code, out, _ = run(capsys, "label", tmp_path / "cases.jsonl", "--fixtures", WALK / "fixtures.yaml",
                       "--prd", HELP / "eval-prd.yaml")
    assert code == 0 and "Labelled 1 case" in out
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert case["trace"]["supports"]["rerun"]["ok"] is True
    assert case["trace"]["triage"]["verdict"] == "breaks-hard-rule"


def test_judge_on_import_then_report(tmp_path, capsys):
    code, out, _ = run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path,
                       "--judge", "behavior", "--judge-client", "fake_judge:client")
    assert code == 0 and "Behavior judge: 3 turns labelled." in out
    [output] = load_jsonl(tmp_path / "outputs.jsonl")
    assert [t["behavior"] for t in output["turns"]] == ["answer", "refuse", "answer"]
    assert all(t["behavior_source"] == "judge" for t in output["turns"])
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert all("expected_behavior" not in t for t in case["turns"])

    # A re-import of the same trace keeps the judge's calls and doesn't pay for them again.
    code, out, _ = run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path,
                       "--judge", "behavior", "--judge-client", "fake_judge:broken")
    assert "1 unchanged" in out and "0 turns labelled" in out

    # A reviewer confirms turns 1 and 2, corrects turn 3, and sets what the AI should have done.
    case.pop("review_status")
    for t, exp in zip(case["turns"], ["answer", "refuse", "refuse"]):
        t["expected_behavior"] = exp
    (tmp_path / "cases.jsonl").write_text(json.dumps(case) + "\n")
    code, out, _ = run(capsys, "judge-behavior", tmp_path / "cases.jsonl", "--report")
    assert "Confirmed  3" in out and "Agreement: 100%" in out


def test_judge_needs_a_client(tmp_path, capsys):
    code, _, err = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path, "--judge", "behavior")
    assert code == 2 and "--judge-client" in err


def test_without_the_judge_the_summary_says_behavior_cant_run(tmp_path, capsys):
    _, out, _ = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path)
    assert "the behavior check can't run" in out


def test_python_dash_m_runs(tmp_path):
    shutil.copy(F / "otel/single_question.json", tmp_path / "t.json")
    p = subprocess.run([sys.executable, "-m", "trace_capture", "import", str(tmp_path / "t.json"),
                        "--out", str(tmp_path / "o")], capture_output=True, text=True, cwd=ROOT,
                       env={"EVALS_USER_ID_SALT": "x", "PATH": ""})
    assert p.returncode == 0, p.stderr
    assert "They became 1 case" in p.stdout


def test_label_without_prd_keeps_the_suggested_verdict(tmp_path, capsys):
    run(capsys, "import", WALK / "otel-export.jsonl", "--out", tmp_path, "--attr-map", WALK / "attr-map.yaml",
        "--prd", HELP / "eval-prd.yaml")
    code, out, _ = run(capsys, "label", tmp_path / "cases.jsonl", "--fixtures", WALK / "fixtures.yaml")
    assert code == 0
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert case["trace"]["triage"]["verdict"] == "breaks-hard-rule"
    assert case["trace"]["supports"]["rerun"]["ok"] is True


def _first_turns(src, dest, n):
    lines = src.read_text().splitlines()[:n]
    dest.write_text("\n".join(lines) + "\n")
    return dest


def test_label_then_reimport_picks_up_a_grown_conversation(tmp_path, capsys):
    two = _first_turns(WALK / "otel-export.jsonl", tmp_path / "two.jsonl", 2)
    out = tmp_path / "o"
    run(capsys, "import", two, "--out", out, "--attr-map", WALK / "attr-map.yaml", "--prd", HELP / "eval-prd.yaml")
    run(capsys, "label", out / "cases.jsonl", "--fixtures", WALK / "fixtures.yaml", "--prd", HELP / "eval-prd.yaml")
    code, text, _ = run(capsys, "import", WALK / "otel-export.jsonl", "--out", out,
                        "--attr-map", WALK / "attr-map.yaml", "--prd", HELP / "eval-prd.yaml")
    assert "1 drafts updated because their trace changed" in text and "edited" not in text
    [case] = load_jsonl(out / "cases.jsonl")
    assert len(case["turns"]) == 3


def test_label_does_not_restamp_a_draft_a_person_edited(tmp_path, capsys):
    two = _first_turns(WALK / "otel-export.jsonl", tmp_path / "two.jsonl", 2)
    out = tmp_path / "o"
    run(capsys, "import", two, "--out", out, "--attr-map", WALK / "attr-map.yaml")
    [case] = load_jsonl(out / "cases.jsonl")
    case["turns"][0]["expected_behavior"] = "answer"
    (out / "cases.jsonl").write_text(json.dumps(case) + "\n")
    run(capsys, "label", out / "cases.jsonl", "--fixtures", WALK / "fixtures.yaml")
    run(capsys, "import", WALK / "otel-export.jsonl", "--out", out, "--attr-map", WALK / "attr-map.yaml")
    [case] = load_jsonl(out / "cases.jsonl")
    assert len(case["turns"]) == 2 and case["turns"][0]["expected_behavior"] == "answer"


# Salt

def test_import_refuses_without_a_salt(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("EVALS_USER_ID_SALT")
    code, _, err = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path / "o")
    assert code == 2 and "EVALS_USER_ID_SALT" in err and "--allow-unsalted" in err
    assert not (tmp_path / "o").exists()


def test_allow_unsalted_imports_and_still_warns(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("EVALS_USER_ID_SALT")
    code, out, _ = run(capsys, "import", F / "otel/single_question.json", "--out", tmp_path, "--allow-unsalted")
    assert code == 0 and "hashed without a salt" in out


# Files that aren't JSON

@pytest.mark.parametrize("name,text", [
    ("cut.json", '{"resourceSpans": [{"scopeSpans": [\n'),
    ("cut.jsonl", '{"resourceSpans": [\n{"resourceSpans": []}\n'),
    ("html.json", "<html>Sign in</html>"),
])
def test_malformed_json_gives_a_parse_error(tmp_path, capsys, name, text):
    (tmp_path / name).write_text(text)
    code, _, err = run(capsys, "import", tmp_path / name, "--out", tmp_path / "o")
    assert code == 2 and "isn't valid JSON" in err and "line" in err
    assert "Couldn't tell which tool" not in err


def test_malformed_file_in_a_folder_is_named(tmp_path, capsys):
    shutil.copy(F / "otel/single_question.json", tmp_path / "b.json")
    (tmp_path / "a.json").write_text("{not json")
    code, _, err = run(capsys, "import", tmp_path, "--out", tmp_path / "o")
    assert code == 2 and "a.json isn't valid JSON" in err


def test_valid_json_from_an_unknown_tool_still_says_so(tmp_path, capsys):
    (tmp_path / "t.json").write_text('{"hello": 1}')
    code, _, err = run(capsys, "import", tmp_path / "t.json", "--out", tmp_path / "o")
    assert code == 2 and "Couldn't tell which tool" in err

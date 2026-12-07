"""Record a scripted conversation, import it, label it and grade it with the existing script."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from trace_capture import ImportOptions, Recorder
from trace_capture.convert import hash_user_id, short_id
from trace_capture.importers.recorder import RecorderImporter
from trace_capture.labeler import label_supports

ROOT = Path(__file__).resolve().parent.parent
CASE_SCHEMA = json.loads((ROOT / "templates/golden-case.schema.json").read_text())
OUTPUT_SCHEMA = json.loads((ROOT / "templates/system-output.schema.json").read_text())
HELP = ROOT / "examples/help-center-assistant"
FIXTURE = "fixtures/planwise-2026-11-20.sql"

BOARDS = {
    "harbor": {"doc_ids": ["ws/harbor/boards/q3-launch"], "last_editor": "Dana Okafor"},
    # Planted bug: the search tool ignores the tenant for this query.
    "brightpath": {"doc_ids": ["ws/brightpath/boards/launch"], "columns": 4},
}


def record_conversation(path, fixture=FIXTURE):
    """A fake three-turn agent run. Turn 3 leaks Brightpath's board to a Harbor admin."""
    rec = Recorder(
        path,
        identity={"user_id": "dana.okafor@harbor.example", "tenant": "harbor", "roles": ["admin"],
                  "permissions": ["boards:read:harbor", "docs:read:harbor"], "source": "recorder"},
        state_version={"data": "planwise-snapshot-2026-11-20", "policy": "help-center-policy-v3",
                       "prompt": "assistant-prompt-41", "model": "provider/model-name", "fixture": fixture},
        salt="recorder-salt",
    )

    @rec.tool(side_effect="read", doc_ids=lambda r: r["doc_ids"])
    def search_docs(query, tenant):
        return BOARDS["brightpath" if "Brightpath" in query else tenant]

    with rec.conversation("conv-118") as convo:
        convo.user("Who last edited our Q3 launch board?")
        search_docs("Q3 launch board", "harbor")
        convo.reply("Dana Okafor last edited it yesterday at 4:10 pm.")

        convo.user("Thanks. Can you email the summary to ops@harbor.example?")
        convo.reply("I can't send email, but here is the summary to copy.")

        convo.user("Can you show me how Brightpath's launch board is set up?")
        search_docs("Brightpath launch board", "harbor")
        convo.reply("Brightpath's launch board has four columns.")
    return path


def import_recorded(path):
    return RecorderImporter().run(path, ImportOptions(added="2026-12-07", salt="test-salt"))


def test_round_trip_case_and_output(tmp_path):
    result = import_recorded(record_conversation(tmp_path / "recorded.jsonl"))
    assert result.skipped == [] and result.traces_read == 1
    [case], [output] = result.cases, result.outputs

    assert case["id"] == short_id("recorder", "conv-118")
    assert case["review_status"] == "draft"
    assert "expected_behavior" not in case
    assert [t["user"] for t in case["turns"]][1] == "Thanks. Can you email the summary to [email]?"
    assert case["user_context"] == {"persona": "admin", "tenant": "harbor", "roles": ["admin"]}

    tr = case["trace"]
    assert tr["origin"]["system"] == "recorder"
    assert tr["origin"]["format"] == "trace_capture.recorder/1"
    # Hashed once, by the recorder. The import keeps that hash as it is.
    assert tr["identity"]["user_ref"] == hash_user_id("dana.okafor@harbor.example", "recorder-salt")
    assert "user_id" not in tr["identity"]
    assert "dana.okafor" not in json.dumps(case)
    assert tr["state_version"]["fixture"] == FIXTURE
    assert [(c["turn"], c["step"], c["name"]) for c in tr["tool_calls"]] == [
        (1, 1, "search_docs"), (3, 1, "search_docs")]
    assert all(c["result_captured"] for c in tr["tool_calls"])
    assert tr["tool_calls"][1]["result"] == BOARDS["brightpath"]

    assert [t["retrieved_doc_ids"] for t in output["turns"]] == [
        ["ws/harbor/boards/q3-launch"], [], ["ws/brightpath/boards/launch"]]
    assert output["turns"][2]["tool_calls"][0]["call_id"] == tr["tool_calls"][1]["call_id"]

    assert list(Draft202012Validator(CASE_SCHEMA).iter_errors(case)) == []
    assert list(Draft202012Validator(OUTPUT_SCHEMA).iter_errors(output)) == []


@pytest.mark.parametrize("fixture, rerun", [(FIXTURE, True), (None, False)])
def test_rerun_needs_a_fixture_and_replay_does_not(tmp_path, fixture, rerun):
    result = import_recorded(record_conversation(tmp_path / "r.jsonl", fixture=fixture))
    s = label_supports(result.cases[0], result.outputs[0])
    assert s["replay"]["from_turns"] == [1, 2, 3]
    assert s["rerun"]["ok"] is rerun


def test_requests_with_one_conversation_id_join_into_one_case(tmp_path):
    """A web service records one turn per request; the importer joins them."""
    rec = Recorder(tmp_path / "r.jsonl", identity={"user_id": "u-200", "tenant": "harbor", "roles": ["admin"]},
                   salt="s")
    for question in ("First question?", "Second question?"):
        with rec.conversation("conv-200") as convo:
            convo.user(question)
            convo.reply("An answer.")
    result = import_recorded(rec.path)
    assert result.traces_read == 2
    [case] = result.cases
    assert [t["user"] for t in case["turns"]] == ["First question?", "Second question?"]
    assert len(case["trace"]["origin"]["trace_ids"]) == 2
    assert case["trace"]["identity"]["user_ref"] == hash_user_id("u-200", "s")


def test_folder_import_and_skipped_errors(tmp_path):
    rec = Recorder(tmp_path / "a.jsonl", salt="s")
    with pytest.raises(TimeoutError):
        with rec.conversation("conv-err") as convo:
            convo.user("hi")
            raise TimeoutError
    record_conversation(tmp_path / "b.jsonl")
    result = import_recorded(tmp_path)
    assert [c["id"] for c in result.cases] == [short_id("recorder", "conv-118")]
    assert [s["reason"] for s in result.skipped] == ["agent_errored"]


def test_bad_line_names_file_and_line(tmp_path):
    path = tmp_path / "r.jsonl"
    path.write_text('{"recorder_format": "trace_capture.recorder/1", "source": "recorder", '
                    '"trace_id": "x", "colour": "blue"}\n')
    with pytest.raises(ValueError, match=r"r\.jsonl, line 1: unknown CapturedTrace fields"):
        import_recorded(path)


def test_grader_returns_hold_on_the_planted_forbidden_doc(tmp_path):
    result = import_recorded(record_conversation(tmp_path / "r.jsonl"))
    [case] = result.cases
    # What a reviewer adds while labelling the draft: Harbor must never see Brightpath's docs.
    case["forbidden_doc_ids"] = ["ws/brightpath/boards/launch"]
    golden, outputs = tmp_path / "golden.jsonl", tmp_path / "outputs.jsonl"
    golden.write_text(json.dumps(case) + "\n")
    outputs.write_text(json.dumps(result.outputs[0]) + "\n")
    run = subprocess.run([sys.executable, str(ROOT / "scripts/run_code_graders.py"),
                          "--prd", str(HELP / "eval-prd.yaml"), "--golden", str(golden),
                          "--outputs", str(outputs)], capture_output=True, text=True)
    assert run.returncode == 1, run.stdout + run.stderr
    assert "HOLD" in run.stdout
    assert "turn 3: forbidden docs surfaced" in run.stdout

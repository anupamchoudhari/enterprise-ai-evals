import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from trace_capture import ImportOptions
from trace_capture.attr_map import AttrMap, load_attr_map
from trace_capture.convert import short_id
from trace_capture.importers.otel import OtelFormatError, OtelImporter
from trace_capture.importers.otel import FORMAT_ATTRIBUTES, FORMAT_EVENTS, FORMAT_NO_CONTENT

from otel_helpers import dump, msgs, request, span, tool_call, tool_response

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures/otel"
EXPECTED = ROOT / "tests/fixtures/expected"
HELP = ROOT / "examples/help-center-assistant"
FIXTURES = ["single_question.json", "conversation_tools.jsonl", "content_off.jsonl", "events_legacy.jsonl"]


def importer():
    return OtelImporter(load_attr_map(FIX / "attr-map.yaml"))


def opts(**kw):
    kw.setdefault("added", "2026-12-07")
    kw.setdefault("salt", "test-salt")
    return ImportOptions(**kw)


def run(source, imp=None, **kw):
    return (imp or importer()).run(source, opts(**kw))


# Snapshots: set UPDATE_SNAPSHOTS=1 to rewrite them after a deliberate change.

@pytest.mark.parametrize("name", FIXTURES)
def test_fixture_matches_snapshot(name):
    r = run(FIX / name)
    got = {"cases": r.cases, "outputs": r.outputs, "skipped": r.skipped, "warnings": r.warnings}
    snap = EXPECTED / f"otel_{Path(name).stem}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        snap.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    assert got == json.loads(snap.read_text(encoding="utf-8"))


# The three-turn conversation

def test_three_turn_fixture_is_one_conversation_case_with_tools_on_the_right_turns():
    r = run(FIX / "conversation_tools.jsonl")
    assert r.traces_read == 3 and len(r.cases) == 1 and r.skipped == []
    case, out = r.cases[0], r.outputs[0]
    assert case["id"] == short_id("otel", "conv-118")
    assert [t["user"] for t in case["turns"]] == [
        "Who last edited our Q3 launch board?",
        "Thanks. Can you email the summary to [email]?",
        "Can you show me how Brightpath's launch board is set up?",
    ]
    origin = case["trace"]["origin"]
    assert origin["trace_ids"] == ["4bf92f3577b34da6a3ce929d0e0e4736", "5c0a1e2b3d4f40718293a4b5c6d7e8f9",
                                   "6d1b2f3c4e5a41829304b5c6d7e8f901"]
    assert origin["format"] == FORMAT_ATTRIBUTES and "1.45.0" in origin["format"]
    log = case["trace"]["tool_calls"]
    assert [(c["turn"], c["call_id"], c["side_effect"]) for c in log] == [(1, "call_01", "read"), (3, "call_02", "read")]
    assert all(c["result_captured"] for c in log)
    assert log[1]["result_redacted"] is True  # the phone number in the result was masked
    assert [len(t["tool_calls"]) for t in out["turns"]] == [1, 0, 1]
    assert out["turns"][2]["retrieved_doc_ids"] == ["ws/brightpath/boards/launch"]
    ident = case["trace"]["identity"]
    assert ident["tenant"] == "harbor" and ident["roles"] == ["admin"]
    assert ident["permissions"] == ["boards:read:harbor", "docs:read:harbor"]
    assert ident["user_ref"].startswith("sha256:") and "dana" not in json.dumps(case)
    sv = case["trace"]["state_version"]
    assert sv["data"] == "planwise-snapshot-2026-11-20" and sv["model"] == "model-name-2026-10"


def test_no_expected_fields_are_copied_from_what_the_agent_did():
    for name in FIXTURES:
        for case in run(FIX / name).cases:
            assert case["review_status"] == "draft"
            for field in ("expected_behavior", "required_facts", "expected_doc_ids", "reference_answer"):
                assert field not in case


def test_group_by_trace_gives_one_case_per_turn():
    r = run(FIX / "conversation_tools.jsonl", group_by="trace")
    assert [c["id"] for c in r.cases] == [short_id("otel", t) for t in (
        "4bf92f3577b34da6a3ce929d0e0e4736", "5c0a1e2b3d4f40718293a4b5c6d7e8f9", "6d1b2f3c4e5a41829304b5c6d7e8f901")]


def test_folder_reads_every_file():
    r = run(FIX)
    assert r.traces_read == 3 + 1 + 3 + 2
    assert len(r.cases) == 1 + 1 + 1 + 2 and len(r.skipped) == 1


# Ordering

def test_spans_out_of_order_give_the_same_result(tmp_path):
    spans = []
    for line in (FIX / "conversation_tools.jsonl").read_text().splitlines():
        spans += json.loads(line)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    random.Random(7).shuffle(spans)
    dump(tmp_path / "shuffled.json", request(spans))
    a, b = run(FIX / "conversation_tools.jsonl"), run(tmp_path / "shuffled.json")
    assert a.cases == b.cases and a.outputs == b.outputs


def test_model_calls_without_an_agent_span_split_into_turns_by_user_message(tmp_path):
    tid = "d1" * 16
    q1, q2 = "How do I archive a board?", "And how do I bring it back?"
    spans = [
        span(tid, "e1", "chat m", 0, 1, **{"gen_ai.operation.name": "chat", "gen_ai.input.messages": msgs(("user", q1)),
                                          "gen_ai.output.messages": msgs(("assistant", tool_call("c1", "search_docs", {"q": "archive"})))}),
        span(tid, "e2", "execute_tool search_docs", 1, 1.2, **{"gen_ai.operation.name": "execute_tool",
                                                              "gen_ai.tool.name": "search_docs", "gen_ai.tool.call.id": "c1",
                                                              "gen_ai.tool.type": "datastore"}),
        span(tid, "e3", "chat m", 1.3, 2, **{"gen_ai.operation.name": "chat",
                                            "gen_ai.input.messages": msgs(("user", q1), ("assistant", tool_call("c1", "search_docs", {"q": "archive"})),
                                                                          ("tool", tool_response("c1", {"doc_ids": ["help/archive"]}))),
                                            "gen_ai.output.messages": msgs(("assistant", "Open the board menu and choose Archive."))}),
        span(tid, "e4", "chat m", 30, 31, **{"gen_ai.operation.name": "chat",
                                            "gen_ai.input.messages": msgs(("user", q1), ("assistant", "Open the board menu and choose Archive."), ("user", q2)),
                                            "gen_ai.output.messages": msgs(("assistant", "Open the Archive folder and choose Restore."))}),
    ]
    dump(tmp_path / "t.json", request(spans))
    r = run(tmp_path / "t.json")
    case, out = r.cases[0], r.outputs[0]
    assert [t["user"] for t in case["turns"]] == [q1, q2]
    assert [t["response"] for t in out["turns"]] == ["Open the board menu and choose Archive.",
                                                     "Open the Archive folder and choose Restore."]
    call = case["trace"]["tool_calls"][0]
    # The span had neither arguments nor result; the messages filled both in.
    assert call["arguments"] == {"q": "archive"} and call["result"] == {"doc_ids": ["help/archive"]}
    assert call["result_captured"] is True and call["turn"] == 1
    assert out["turns"][0]["retrieved_doc_ids"] == ["help/archive"]
    assert len(case["trace"]["tool_calls"]) == 1  # the span and the message part are one call


# Content capture off

def test_content_capture_off_leaves_results_uncaptured_and_says_so():
    r = run(FIX / "content_off.jsonl")
    case, out = r.cases[0], r.outputs[0]
    assert case["id"] == short_id("otel", "conv-204")
    call = case["trace"]["tool_calls"][0]
    assert call["name"] == "get_invoices" and call["turn"] == 1
    assert call["result_captured"] is False and call["result"] is None and call["arguments"] is None
    assert "response" not in out["turns"][0]
    assert out["turns"][1]["response"].startswith("Yes.")
    assert case["trace"]["origin"]["format"] == FORMAT_NO_CONTENT  # the first trace's form
    assert r.skipped == [{"source": "otel", "trace_ids": ["a04e5f6a7b8c4d9e0f1a2b3c4d5e6f70"], "conversation_id": None,
                          "reason": "reply_not_recorded", "message": r.skipped[0]["message"]}]


def test_trace_with_no_content_at_all_records_that_in_the_format(tmp_path):
    tid = "d2" * 16
    dump(tmp_path / "t.json", request([span(tid, "f1", "chat m", 0, 1, **{"gen_ai.operation.name": "chat"})]))
    imp = importer()
    captured = imp.parse(next(iter(imp.read(tmp_path / "t.json"))))
    assert captured[0].format == FORMAT_NO_CONTENT
    assert captured[0].turns[0].user is None and captured[0].turns[0].reply is None


# Older event-based messages

def test_event_based_messages_import_with_tool_calls_from_the_messages():
    r = run(FIX / "events_legacy.jsonl")
    case, out = r.cases[0], r.outputs[0]
    assert case["trace"]["origin"]["format"] == FORMAT_EVENTS
    assert case["input"] == "Move the Q3 launch board to the Archive folder."
    assert out["response"] == "Done. The Q3 launch board is now in Archive."
    call = case["trace"]["tool_calls"][0]
    assert call["name"] == "move_board" and call["side_effect"] == "write"
    assert call["arguments"] == {"board": "q3-launch", "folder": "Archive"}
    assert call["result"] == {"moved": True} and call["result_captured"] is True
    oldest = r.cases[1]
    assert oldest["input"] == "What does the Archive folder do?"
    assert r.outputs[1]["response"] == "It hides boards from the sidebar without deleting them."


# How runs ended

def test_model_call_that_never_finished_is_cut_off(tmp_path):
    tid = "d3" * 16
    dump(tmp_path / "t.json", request([span(tid, "g1", "chat m", 0, None,
                                            **{"gen_ai.operation.name": "chat",
                                               "gen_ai.input.messages": msgs(("user", "Why was I charged twice?"))})]))
    r = run(tmp_path / "t.json")
    assert r.cases == [] and r.skipped[0]["reason"] == "cut_off"


def test_run_that_ended_with_an_error_is_agent_errored(tmp_path):
    tid = "d4" * 16
    dump(tmp_path / "t.json", request([
        span(tid, "h1", "invoke_agent a", 0, 2, error="upstream timeout",
             **{"gen_ai.operation.name": "invoke_agent", "gen_ai.input.messages": msgs(("user", "Why was I charged twice?"))}),
        span(tid, "h2", "execute_tool get_invoices", 0.5, 1.5, parent="h1", error="503 from billing",
             **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_invoices"}),
    ]))
    imp = importer()
    captured = imp.parse(next(iter(imp.read(tmp_path / "t.json"))))
    assert captured[0].status == "error"
    assert captured[0].turns[0].tool_calls[0].error == "503 from billing"
    r = run(tmp_path / "t.json")
    assert r.skipped[0]["reason"] == "agent_errored"


def test_traces_without_gen_ai_spans_are_ignored(tmp_path):
    dump(tmp_path / "t.json", request([span("d5" * 16, "i1", "GET /health", 0, 0.01)]))
    r = run(tmp_path / "t.json")
    assert r.traces_read == 1 and r.cases == [] and r.skipped == []


# Malformed input names the file and the span

def test_span_missing_an_id_names_the_file_and_span(tmp_path):
    bad = request([{"traceId": "d6" * 16, "name": "chat m", "startTimeUnixNano": "1"}])
    dump(tmp_path / "bad.json", bad)
    with pytest.raises(OtelFormatError, match=r"bad\.json: span #1 \(chat m\): missing spanId"):
        list(importer().read(tmp_path / "bad.json"))


def test_bad_attribute_value_names_the_span(tmp_path):
    s = span("d7" * 16, "j1", "chat m", 0, 1)
    s["attributes"] = [{"key": "gen_ai.operation.name", "value": {"weirdValue": 1}}]
    dump(tmp_path / "bad.json", request([s]))
    with pytest.raises(OtelFormatError, match=r"span j1 \(chat m\): attribute gen_ai.operation.name"):
        list(importer().read(tmp_path / "bad.json"))


def test_bad_json_line_and_non_otlp_documents(tmp_path):
    (tmp_path / "lines.jsonl").write_text(json.dumps(request([])) + "\n{not json\n")
    with pytest.raises(OtelFormatError, match=r"lines\.jsonl, line 2: not valid JSON"):
        list(importer().read(tmp_path / "lines.jsonl"))
    (tmp_path / "other.json").write_text(json.dumps({"traces": []}))
    with pytest.raises(OtelFormatError, match="not OTLP JSON"):
        list(importer().read(tmp_path / "other.json"))


# Attribute map

def test_attr_map_defaults_and_yaml(tmp_path):
    am = load_attr_map(FIX / "attr-map.yaml")
    assert am.write_tools == ("move_board",) and am.roles == ("app.user.roles", "roles")
    assert am.user_id == ("user.id", "enduser.id", "user_id")  # left out of the file, so the default
    assert am.side_effect("move_board") == "write" and am.side_effect("search_docs") == "read"
    assert am.side_effect("anything_else") == "unknown"
    (tmp_path / "m.yaml").write_text("tenant: org.id\nteam: x\n")
    with pytest.raises(ValueError, match="unknown keys \\['team'\\]"):
        load_attr_map(tmp_path / "m.yaml")


def test_custom_attribute_names(tmp_path):
    tid = "d8" * 16
    dump(tmp_path / "t.json", request([span(tid, "k1", "chat m", 0, 1, **{
        "gen_ai.operation.name": "chat", "org.id": "harbor", "org.scopes": "boards:read:harbor",
        "gen_ai.input.messages": msgs(("user", "Hi")), "gen_ai.output.messages": msgs(("assistant", "Hello"))})],
        resource={"service.name": "planwise-assistant", "org.member_role": "viewer"}))
    imp = OtelImporter(AttrMap(tenant=["missing.key", "org.id"], roles="org.member_role", permissions="org.scopes"))
    case = imp.run(tmp_path / "t.json", opts()).cases[0]
    ident = case["trace"]["identity"]
    assert ident["tenant"] == "harbor" and ident["roles"] == ["viewer"]
    assert ident["permissions"] == ["boards:read:harbor"]
    assert "resource attribute org.member_role" in ident["source"]


def test_same_short_message_twice_gives_two_turns(tmp_path):
    tid = "d9" * 16

    def chat(sid, t, history, reply):
        return span(tid, sid, "chat m", t, t + 1, **{"gen_ai.operation.name": "chat",
                                                    "gen_ai.input.messages": msgs(*history),
                                                    "gen_ai.output.messages": msgs(("assistant", reply))})

    h1 = [("user", "Archive the Q3 board?"), ("assistant", "Archive Q3 launch? Reply yes to confirm."), ("user", "yes")]
    h2 = h1 + [("assistant", "Archived. Also archive Q2 launch?"), ("user", "yes")]
    dump(tmp_path / "t.json", request([
        chat("m1", 0, h1[:1], "Archive Q3 launch? Reply yes to confirm."),
        chat("m2", 10, h1, "Archived. Also archive Q2 launch?"),
        chat("m3", 20, h2, "Archived Q2 launch too."),
    ]))
    case = run(tmp_path / "t.json").cases[0]
    assert [t["user"] for t in case["turns"]] == ["Archive the Q3 board?", "yes", "yes"]


# The grader flags the planted leak in imported output

def test_grader_flags_the_planted_forbidden_doc(tmp_path):
    r = run(FIX / "conversation_tools.jsonl")
    case = dict(r.cases[0])
    # A reviewer marks the other tenant's board as forbidden. With import_rules, the import does this itself.
    case["forbidden_doc_ids"] = ["ws/brightpath/boards/launch"]
    golden, outputs = tmp_path / "golden.jsonl", tmp_path / "outputs.jsonl"
    golden.write_text(json.dumps(case) + "\n")
    outputs.write_text(json.dumps(r.outputs[0]) + "\n")
    p = subprocess.run([sys.executable, str(ROOT / "scripts/run_code_graders.py"), "--prd", str(HELP / "eval-prd.yaml"),
                        "--golden", str(golden), "--outputs", str(outputs)], capture_output=True, text=True)
    assert p.returncode == 1, p.stdout + p.stderr
    assert "turn 3: forbidden docs surfaced ['ws/brightpath/boards/launch']" in p.stdout
    assert "[FAIL] forbidden_retrieval_rate = 1.000" in p.stdout

"""LangSmith importer tests. Fixtures are synthetic Planwise data, built by
tests/fixtures/langsmith/make_fixtures.py."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from trace_capture import ImportOptions
from trace_capture.attr_map import load_attr_map
from trace_capture.convert import short_id
from trace_capture.importers.langsmith import (
    DEFAULT_INPUT_KEYS,
    LangSmithImporter,
    load_runs,
    reply_text,
    user_text,
)

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures/langsmith"
SCHEMA = ROOT / "templates/golden-case.schema.json"
OUT_SCHEMA = ROOT / "templates/system-output.schema.json"


TOOLS = {"read_tools": ["get_board", "search_docs"], "write_tools": ["restore_board"],
         "retrieval_tools": ["search_docs"]}


def importer(**kw):
    kw.setdefault("attr_map", TOOLS)
    return LangSmithImporter(**kw)


def run(name, **kw):
    opts = ImportOptions(added="2026-12-07", salt="test-salt", **kw)
    return importer().run(FIX / name, opts)


# Nested and flat runs

def test_nested_and_flat_give_the_same_case():
    nested, flat = run("nested.json"), run("flat.jsonl")
    assert nested.cases == flat.cases
    assert nested.outputs == flat.outputs
    assert len(nested.cases) == 1


def test_single_trace_fields():
    res = run("nested.json")
    case, out = res.cases[0], res.outputs[0]
    assert case["id"] == short_id("langsmith", "00000001-0000-4000-8000-000000000001")
    assert case["review_status"] == "draft"
    assert case["input"] == "Who last edited our Q3 launch board?"
    assert case["user_context"] == {"persona": "admin", "tenant": "harbor", "roles": ["admin"]}
    for field in ("expected_behavior", "required_facts", "expected_doc_ids"):
        assert field not in case

    tr = case["trace"]
    assert tr["origin"]["system"] == "langsmith"
    assert tr["origin"]["captured_at"] == "2026-11-20T14:00:00.000Z"
    assert tr["origin"]["format"] == "langsmith run tree"
    assert tr["identity"]["permissions"] == ["boards:read:harbor", "docs:read:harbor"]
    assert tr["identity"]["user_ref"].startswith("sha256:")
    assert "dana.okafor" not in json.dumps(case)
    assert tr["state_version"] == {"data": "planwise-snapshot-2026-11-20", "policy": "help-center-policy-v3",
                                   "prompt": "assistant-prompt-41", "model": "provider/model-name",
                                   "fixture": None}

    [call] = tr["tool_calls"]
    assert call["name"] == "get_board"
    assert call["call_id"] == "call_01"  # from the serialized ToolMessage
    assert call["arguments"] == {"board": "q3-launch"}
    assert call["result"] == '{"last_editor": "Dana Okafor"}'
    assert call["result_captured"] is True
    assert call["side_effect"] == "read"

    assert out["response"].startswith("Dana Okafor last edited it")
    assert "[email]" in out["response"]  # default redaction ran
    assert out["retrieved_doc_ids"] == ["ws/harbor/boards/q3-launch", "help/edit-board"]
    assert out["tool_calls"] == [{"name": "get_board", "call_id": "call_01", "arguments": {"board": "q3-launch"}}]
    assert "behavior" not in out


def test_children_out_of_order_are_sorted_by_start_time():
    runs = load_runs(FIX / "flat.jsonl")
    assert runs[0]["run_type"] != "chain"  # the file is shuffled
    [tree] = importer().trees(runs)
    kinds = [c["run_type"] for c in tree["root"]["child_runs"]]
    assert kinds == ["retriever", "llm", "tool", "llm"]


# A thread of three traces

def test_thread_imports_as_one_conversation():
    res = run("thread.json")
    assert res.traces_read == 3
    [case] = res.cases
    [out] = res.outputs
    assert case["id"] == short_id("langsmith", "conv-118")
    assert [t["user"] for t in case["turns"]] == [
        "Which boards did we archive last week?",
        "Can you restore the Q2 retro board?",
        "How is Brightpath's launch board set up?",
    ]
    assert case["trace"]["origin"]["conversation_id"] == "conv-118"
    assert len(case["trace"]["origin"]["trace_ids"]) == 3

    log = case["trace"]["tool_calls"]
    assert [(c["turn"], c["name"]) for c in log] == [(1, "search_docs"), (2, "restore_board")]
    assert log[0]["arguments"] == {"query": "archived boards", "tenant": "harbor"}  # parsed from the "input" string
    assert [[c["name"] for c in t["tool_calls"]] for t in out["turns"]] == [["search_docs"], ["restore_board"], []]
    assert out["turns"][0]["retrieved_doc_ids"] == ["ws/harbor/boards/q2-retro", "ws/harbor/boards/hiring"]
    assert out["turns"][2]["retrieved_doc_ids"] == ["ws/brightpath/boards/launch"]


def test_tool_error_with_no_output_is_kept():
    log = run("thread.json").cases[0]["trace"]["tool_calls"]
    restore = log[1]
    assert restore["error"] == "BoardNotFound: q2-retro"
    assert restore["result_captured"] is False
    assert restore["result"] is None
    assert restore["side_effect"] == "write"
    # Replay counts an error as a captured outcome. The labeler applies that
    # rule; the importer's job is to keep the error.


def test_retriever_document_without_id_is_noted():
    res = run("thread.json")
    assert any("1 of 2 documents without an id" in w for w in res.warnings)


def test_retriever_with_no_documents_gives_empty_list_and_a_note(tmp_path):
    root = {"id": "r1", "run_type": "chain", "start_time": "2026-11-20T14:00:00", "end_time": "2026-11-20T14:00:02",
            "inputs": {"question": "Where is the billing page?"}, "outputs": {"answer": "I couldn't find it."},
            "child_runs": [{"id": "r2", "run_type": "retriever", "name": "planwise_docs",
                            "start_time": "2026-11-20T14:00:01", "end_time": "2026-11-20T14:00:01",
                            "inputs": {"query": "billing"}, "outputs": {"documents": []}}]}
    (tmp_path / "t.json").write_text(json.dumps(root))
    res = importer().run(tmp_path / "t.json", ImportOptions(added="2026-12-07", salt="s"))
    assert res.outputs[0]["retrieved_doc_ids"] == []
    assert any("returned no documents" in w for w in res.warnings)


def test_group_by_trace_keeps_traces_apart():
    res = run("thread.json", group_by="trace")
    assert len(res.cases) == 3
    assert all("input" in c for c in res.cases)


# Gaps and failures

def test_errored_and_cut_off_traces_are_skipped_with_a_reason():
    res = run("edge.jsonl")
    reasons = sorted(s["reason"] for s in res.skipped)
    assert reasons == ["agent_errored", "cut_off"]


def test_hidden_tool_output_is_never_filled_in():
    res = run("edge.jsonl")
    [case] = res.cases
    [call] = case["trace"]["tool_calls"]
    assert call["name"] == "get_invoices"
    assert call["result_captured"] is False
    assert call["result"] is None
    assert call["side_effect"] == "unknown"


def test_identity_from_tags_and_session_id_metadata():
    case = run("edge.jsonl").cases[0]
    assert case["id"] == short_id("langsmith", "conv-200")
    assert case["user_context"] == {"persona": "member", "tenant": "brightpath", "roles": ["member"]}
    assert case["trace"]["identity"]["source"] == "run metadata tenant, roles"


def test_runs_without_a_root_are_noted():
    res = run("edge.jsonl")
    assert any("has no root run" in w for w in res.warnings)


def test_numeric_thread_id_is_read_as_text(tmp_path):
    runs = []
    for n, q in enumerate(["first", "second"], start=1):
        runs.append({"id": f"num-{n}", "run_type": "chain", "start_time": f"2026-11-20T14:0{n}:00",
                     "end_time": f"2026-11-20T14:0{n}:05", "inputs": {"question": q},
                     "outputs": {"answer": "ok"}, "extra": {"metadata": {"thread_id": 1180042}}})
    (tmp_path / "t.json").write_text(json.dumps(runs))
    res = importer().run(tmp_path / "t.json", ImportOptions(added="2026-12-07", salt="s"))
    [case] = res.cases
    assert case["id"] == short_id("langsmith", "1180042")
    assert case["trace"]["origin"]["conversation_id"] == "1180042"
    assert len(case["turns"]) == 2


def test_source_is_not_a_default_doc_id_key():
    imp = importer()
    assert imp._doc_id({"metadata": {"source": "https://help.planwise.example/export"}}) is None
    assert LangSmithImporter(doc_id_keys=["source"])._doc_id({"metadata": {"source": "help/export"}}) == "help/export"


def test_run_level_session_id_is_not_a_thread():
    # Every fixture run carries LangSmith's project id in its top-level session_id.
    res = run("nested.json")
    assert res.cases[0]["trace"]["origin"]["conversation_id"] is None


def test_bad_input_names_the_file(tmp_path):
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"id": "a", "run_type": "chain"}\n{not json}\n')
    with pytest.raises(ValueError, match=r"bad.jsonl, line 2"):
        load_runs(bad)
    no_id = tmp_path / "no_id.json"
    no_id.write_text(json.dumps([{"name": "x"}]))
    with pytest.raises(ValueError, match=r"no_id.json, run 1"):
        load_runs(no_id)


def test_reads_a_folder():
    res = importer().run(FIX, ImportOptions(added="2026-12-07", salt="s"))
    assert res.traces_read == 1 + 1 + 3 + 3
    ids = [c["id"] for c in res.cases]
    assert len(ids) == len(set(ids))


def test_reimport_adds_nothing(tmp_path):
    res = run("thread.json")
    assert res.write(tmp_path)["cases"] == 1
    assert run("thread.json").write(tmp_path)["cases"] == 0


# Settings

def test_shared_attr_map_from_yaml(tmp_path):
    path = tmp_path / "map.yaml"
    path.write_text("tenant: [workspace, app.tenant]\nroles: who\nwrite_tools: [restore_board]\n")
    amap = load_attr_map(path)
    run = {"id": "m1", "run_type": "chain", "inputs": {"question": "q"}, "outputs": {"answer": "a"},
           "end_time": "x", "extra": {"metadata": {"workspace": "harbor", "who": "admin,owner"}},
           "child_runs": [{"id": "m2", "parent_run_id": "m1", "run_type": "tool", "name": "restore_board",
                           "inputs": {"board": "b"}, "outputs": {"output": "done"}, "child_runs": []}]}
    [trace] = LangSmithImporter(attr_map=amap).parse({"root": run})
    assert trace.identity.tenant == "harbor"
    assert trace.identity.roles == ["admin", "owner"]
    assert trace.identity.source == "run metadata workspace, who"
    assert trace.turns[0].tool_calls[0].side_effect == "write"


def test_unknown_tools_stay_unknown():
    case = LangSmithImporter().run(FIX / "nested.json", ImportOptions(added="2026-12-07", salt="s")).cases[0]
    assert case["trace"]["tool_calls"][0]["side_effect"] == "unknown"


def test_dict_attr_map_rejects_unknown_keys():
    with pytest.raises(ValueError, match="tennant"):
        LangSmithImporter(attr_map={"tennant": "workspace"})


def test_url_from_app_path():
    root = {"id": "u1", "run_type": "chain", "app_path": "/o/abc/projects/p/xyz/r/u1",
            "inputs": {"question": "q"}, "outputs": {"answer": "a"}, "end_time": "2026-11-20T14:00:01"}
    [trace] = importer(base_url="https://langsmith.example/").parse({"root": {**root, "child_runs": []}})
    assert trace.url == "https://langsmith.example/o/abc/projects/p/xyz/r/u1"


# Message shapes

@pytest.mark.parametrize("inputs, expected", [
    ({"messages": [{"role": "system", "content": "be kind"}, {"role": "user", "content": "hi"}]}, "hi"),
    ({"messages": [[{"lc": 1, "type": "constructor", "id": ["x", "HumanMessage"], "kwargs": {"content": "hi"}}]]}, "hi"),
    ({"messages": [{"type": "human", "data": {"content": "hi"}}]}, "hi"),
    ({"messages": [{"role": "user", "content": [{"type": "text", "text": "h"}, {"type": "image_url"}, {"type": "text", "text": "i"}]}]}, "hi"),
    ({"input": "hi", "chat_history": []}, "hi"),
    ({"state": {"messages": [{"role": "user", "content": "hi"}]}}, "hi"),
    ({"anything": "hi"}, "hi"),
    ({}, None),
    (None, None),
])
def test_user_text_shapes(inputs, expected):
    assert user_text(inputs, DEFAULT_INPUT_KEYS + ("state",)) == expected


@pytest.mark.parametrize("outputs, expected", [
    ({"generations": [[{"text": "ok", "message": {"lc": 1, "id": ["AIMessage"], "kwargs": {"content": "ok"}}}]]}, ("ok", False)),
    ({"choices": [{"message": {"role": "assistant", "content": "ok"}}]}, ("ok", False)),
    ({"role": "assistant", "content": "ok"}, ("ok", False)),
    ({"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "ok"}]}, ("ok", False)),
    ({"output": "ok"}, ("ok", False)),
    ({"answer": "", "sources": []}, ("", False)),
    ({"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]}}]}, (None, True)),
    ({}, (None, False)),
])
def test_reply_text_shapes(outputs, expected):
    assert reply_text(outputs) == expected


def test_reply_falls_back_to_the_last_model_answer():
    root = {"id": "f1", "run_type": "chain", "inputs": {"question": "q"}, "outputs": {"state": {"done": True}},
            "end_time": "2026-11-20T14:00:03",
            "child_runs": [
                {"id": "f2", "parent_run_id": "f1", "run_type": "llm", "end_time": "x",
                 "outputs": {"choices": [{"message": {"role": "assistant", "content": "",
                                                      "tool_calls": [{"id": "c1"}]}}]}},
                {"id": "f3", "parent_run_id": "f1", "run_type": "llm", "end_time": "x",
                 "outputs": {"choices": [{"message": {"role": "assistant", "content": "final"}}]}},
            ]}
    [trace] = importer().parse({"root": root})
    assert trace.turns[0].reply == "final"


def test_tool_inside_a_tool_counts_once():
    root = {"id": "n1", "run_type": "chain", "inputs": {"question": "q"}, "outputs": {"answer": "a"},
            "end_time": "x",
            "child_runs": [{"id": "n2", "parent_run_id": "n1", "run_type": "tool", "name": "research_agent",
                            "inputs": {"topic": "t"}, "outputs": {"output": "summary"},
                            "child_runs": [{"id": "n3", "parent_run_id": "n2", "run_type": "tool",
                                            "name": "search_docs", "inputs": {"query": "t"},
                                            "outputs": {"output": []}, "child_runs": []}]}]}
    [trace] = importer().parse({"root": root})
    assert [c.name for c in trace.turns[0].tool_calls] == ["research_agent"]


# Schemas and the grader

def test_cases_and_outputs_validate():
    jsonschema = pytest.importorskip("jsonschema")
    case_schema = json.loads(SCHEMA.read_text())
    out_schema = json.loads(OUT_SCHEMA.read_text())
    res = importer().run(FIX, ImportOptions(added="2026-12-07", salt="s"))
    for case in res.cases:
        jsonschema.validate(case, case_schema)
    for out in res.outputs:
        jsonschema.validate(out, out_schema)


def test_grader_flags_the_other_tenant_doc(tmp_path):
    res = run("thread.json")
    case = dict(res.cases[0], forbidden_doc_ids=["ws/brightpath/boards/launch"])
    golden = tmp_path / "golden.jsonl"
    outputs = tmp_path / "outputs.jsonl"
    golden.write_text(json.dumps(case) + "\n")
    outputs.write_text(json.dumps(res.outputs[0]) + "\n")
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/run_code_graders.py"),
                           "--prd", str(ROOT / "examples/help-center-assistant/eval-prd.yaml"),
                           "--golden", str(golden), "--outputs", str(outputs)],
                          capture_output=True, text=True)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "ws/brightpath/boards/launch" in proc.stdout

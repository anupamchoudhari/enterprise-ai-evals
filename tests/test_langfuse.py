import base64
import io
import json
import os
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from trace_capture import ImportOptions
from trace_capture.attr_map import load_attr_map
from trace_capture.convert import short_id
from trace_capture.importers.langfuse import (FORMAT_EXPORT, FORMAT_ROWS, LangfuseAPIError, LangfuseFormatError,
                                              LangfuseImporter, fetch_observations)

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests/fixtures/langfuse"
EXPECTED = ROOT / "tests/fixtures/expected"
FIXTURES = ["export_nested.json", "session.json", "otel_via_langfuse.json", "otel_content_on_observations.json"]
HOST = "https://langfuse.example"


def importer():
    return LangfuseImporter(load_attr_map(FIX / "attr-map.yaml"), host=HOST)


def opts(**kw):
    kw.setdefault("added", "2026-12-07")
    kw.setdefault("salt", "test-salt")
    return ImportOptions(**kw)


def run(source, **kw):
    return importer().run(source, opts(**kw))


class FakeAPI:
    """Stands in for urllib.request.urlopen: serves the recorded pages in order and records each request."""

    def __init__(self, *pages, error=None):
        self.pages = [json.loads((FIX / "api" / p).read_text()) for p in pages]
        self.requests = []
        self.error = error

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        if self.error:
            raise self.error
        return io.BytesIO(json.dumps(self.pages[len(self.requests) - 1]).encode())


def keys():
    return {"public_key": "pk-lf-test", "secret_key": "sk-lf-secret"}


def snapshot(name, result):
    got = {"cases": result.cases, "outputs": result.outputs, "skipped": result.skipped, "warnings": result.warnings}
    snap = EXPECTED / f"langfuse_{name}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        snap.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    assert got == json.loads(snap.read_text(encoding="utf-8"))


# Snapshots: set UPDATE_SNAPSHOTS=1 to rewrite them after a deliberate change.

@pytest.mark.parametrize("name", FIXTURES)
def test_export_matches_snapshot(name):
    snapshot(Path(name).stem, run(FIX / name))


def test_api_pull_matches_snapshot():
    api = FakeAPI("page1.json", "page2.json")
    snapshot("api_pull", importer().pull(trace_id="c2657018-e6ff-40aa-9353-70b34f516266", options=opts(),
                                         opener=api, **keys()))


# A session of three traces

def test_three_trace_session_is_one_three_turn_conversation():
    r = run(FIX / "session.json")
    assert r.traces_read == 4 and len(r.cases) == 1
    case, out = r.cases[0], r.outputs[0]
    assert case["id"] == short_id("langfuse", "sess-77")
    assert [t["user"] for t in case["turns"]] == ["Why was I charged twice this month?",
                                                  "So will the second charge be refunded?",
                                                  "Yes please, refund it."]
    assert case["trace"]["origin"]["trace_ids"][0] == "7d10b3c2-91aa-4c55-8f0e-2b6f9a0c1d11"
    assert case["trace"]["origin"]["format"] == FORMAT_EXPORT
    log = case["trace"]["tool_calls"]
    assert [(c["turn"], c["name"], c["side_effect"]) for c in log] == [(1, "get_invoices", "read"),
                                                                       (3, "refund_charge", "write")]
    assert log[0]["result_captured"] is False and log[0]["result"] is None
    assert log[1]["error"] == "refund service unavailable"
    assert [len(t["tool_calls"]) for t in out["turns"]] == [1, 0, 1]
    ident = case["trace"]["identity"]
    assert ident["tenant"] == "northwind" and ident["permissions"] == ["invoices:read:northwind",
                                                                        "refunds:write:northwind"]
    assert case["trace"]["state_version"]["data"] == "billing-snapshot-2026-11-20"


def test_generation_that_never_ended_is_skipped_as_cut_off():
    r = run(FIX / "session.json")
    assert [(s["conversation_id"], s["reason"]) for s in r.skipped] == [("sess-90", "cut_off")]


def test_no_expected_fields_are_copied_from_what_the_agent_did():
    for name in FIXTURES:
        for case in run(FIX / name).cases:
            assert case["review_status"] == "draft"
            for field in ("expected_behavior", "required_facts", "expected_doc_ids", "reference_answer"):
                assert field not in case


# Nested observations

def test_tool_observations_land_in_the_replay_log_with_their_results():
    r = run(FIX / "export_nested.json")
    case, out = r.cases[0], r.outputs[0]
    assert case["input"] == "How do I export a board to CSV?"  # from the agent's {"question": ...} input
    assert out["response"] == "Open the board, choose the board menu, then Export, then CSV."
    log = case["trace"]["tool_calls"]
    assert len(log) == 1  # the TOOL observation and the tool call in the generation are one call
    assert log[0]["call_id"] == "call_s1" and log[0]["result_captured"] is True
    assert log[0]["result"]["documents"][0]["metadata"]["id"] == "help/export-board"
    assert out["retrieved_doc_ids"] == ["help/export-board", "help/import-csv"]
    sv = case["trace"]["state_version"]
    assert sv["prompt"] == "help-assistant v41" and sv["data"] == "planwise-help-2026-11"  # from a key:value tag
    assert case["trace"]["origin"]["url"] == f"{HOST}/project/planwise/traces/3a9c1e7d-0b52-4f6e-9a18-5c2d7e4f1b90"
    assert case["trace"]["identity"]["roles"] == ["member"]


def test_tool_calls_only_in_generation_messages(tmp_path):
    call = {"id": "c9", "type": "function", "function": {"name": "get_board", "arguments": "{\"board\": \"q3\"}"}}
    trace = {"id": "dd000000-0000-4000-8000-000000000001", "timestamp": "2026-11-20T15:00:00Z",
             "input": "Show the Q3 board", "output": "Here it is.", "observations": [
                 {"id": "g1", "type": "GENERATION", "startTime": "2026-11-20T15:00:00.1Z", "endTime": "2026-11-20T15:00:01Z",
                  "input": [{"role": "user", "content": "Show the Q3 board"}],
                  "output": {"role": "assistant", "content": None, "tool_calls": [call]}},
                 {"id": "g2", "type": "GENERATION", "startTime": "2026-11-20T15:00:02Z", "endTime": "2026-11-20T15:00:03Z",
                  "input": {"messages": [{"role": "user", "content": "Show the Q3 board"},
                                         {"role": "assistant", "content": None, "tool_calls": [call]},
                                         {"role": "tool", "tool_call_id": "c9", "content": "{\"columns\": 4}"}]},
                  "output": "Here it is."}]}
    (tmp_path / "t.json").write_text(json.dumps(trace))
    log = run(tmp_path / "t.json").cases[0]["trace"]["tool_calls"]
    assert [(c["name"], c["arguments"], c["result"], c["side_effect"]) for c in log] == [
        ("get_board", {"board": "q3"}, {"columns": 4}, "unknown")]


# OpenTelemetry spans sent to Langfuse

def test_gen_ai_metadata_goes_through_the_opentelemetry_mapping():
    r = run(FIX / "otel_via_langfuse.json")
    case, out = r.cases[0], r.outputs[0]
    assert case["trace"]["origin"]["system"] == "langfuse"
    assert case["trace"]["origin"]["format"].endswith(", via Langfuse")
    assert case["trace"]["origin"]["format"].startswith("gen_ai attributes")
    assert case["input"] == "Archive the Q2 board." and out["response"] == "Done. Q2 is archived."
    call = case["trace"]["tool_calls"][0]
    assert call["name"] == "move_board" and call["side_effect"] == "write" and call["result"] == {"moved": True}
    ident = case["trace"]["identity"]
    assert ident["tenant"] == "harbor" and ident["roles"] == ["member"]  # from Langfuse metadata and tags
    assert ident["user_ref"].startswith("sha256:")


def test_content_on_observations_fills_what_the_span_attributes_left_out():
    r = run(FIX / "otel_content_on_observations.json")
    assert r.skipped == []
    case, out = r.cases[0], r.outputs[0]
    assert case["trace"]["origin"]["format"].endswith(", via Langfuse")
    assert case["input"] == "Archive the Q1 board." and out["response"] == "Done. Q1 is archived."
    call = case["trace"]["tool_calls"][0]
    assert call["call_id"] == "call_m1" and call["side_effect"] == "write"
    assert call["arguments"] == {"board": "q1", "folder": "Archive"}
    assert call["result"] == {"moved": True} and call["result_captured"] is True
    sv = case["trace"]["state_version"]
    assert sv["prompt"] == "help-assistant v42" and sv["model"] == "model-name-2026-10"


# Shapes with no clear text

def test_unfamiliar_input_is_left_out_with_a_warning(tmp_path):
    trace = {"id": "ee000000-0000-4000-8000-000000000001", "timestamp": "2026-11-20T16:00:00Z",
             "input": {"system": "You are X", "ctx": {"tenant": "harbor"}}, "output": "Hello", "observations": []}
    (tmp_path / "t.json").write_text(json.dumps(trace))
    r = run(tmp_path / "t.json")
    assert r.cases == [] and r.skipped[0]["reason"] == "no_user_message"
    assert any("trace input has no clear text" in w and "'ctx', 'system'" in w for w in r.warnings)


def test_unfamiliar_output_is_left_out_and_single_string_dicts_are_read(tmp_path):
    traces = [
        {"id": "ee000000-0000-4000-8000-000000000002", "timestamp": "2026-11-20T16:00:00Z",
         "input": {"ask": "How do I share a board?"}, "output": {"status": "ok", "n": 3}, "observations": []},
        {"id": "ee000000-0000-4000-8000-000000000003", "timestamp": "2026-11-20T16:01:00Z",
         "input": "Hi", "output": {"reply_text": "Hello!"}, "observations": []},
    ]
    (tmp_path / "t.json").write_text(json.dumps(traces))
    r = run(tmp_path / "t.json")
    assert [c["input"] for c in r.cases] == ["Hi"] and r.outputs[0]["response"] == "Hello!"
    assert r.skipped[0]["trace_ids"] == ["ee000000-0000-4000-8000-000000000002"]
    assert any("trace output has no clear text" in w for w in r.warnings)
    assert not any('"status"' in json.dumps(c) for c in r.cases + r.outputs)


# The API pull

def test_pull_follows_the_cursor_and_sends_keys_only_in_the_header():
    api = FakeAPI("page1.json", "page2.json")
    r = importer().pull(trace_id="c2657018-e6ff-40aa-9353-70b34f516266", options=opts(), opener=api, **keys())
    assert len(api.requests) == 2
    first = urllib.parse.urlparse(api.requests[0].full_url)
    q = urllib.parse.parse_qs(first.query)
    assert first.path == "/api/public/v2/observations"
    assert q["traceId"] == ["c2657018-e6ff-40aa-9353-70b34f516266"]
    assert "io" in q["fields"][0].split(",") and q["fromStartTime"] and q["toStartTime"]
    assert "cursor" not in q
    assert urllib.parse.parse_qs(urllib.parse.urlparse(api.requests[1].full_url).query)["cursor"] == ["cur-2"]
    expected = "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-secret").decode()
    assert api.requests[0].get_header("Authorization") == expected
    case, out = r.cases[0], r.outputs[0]
    assert case["trace"]["origin"]["format"] == FORMAT_ROWS
    assert case["input"] == "Who last edited our Q3 launch board?"
    assert out["retrieved_doc_ids"] == ["ws/harbor/boards/q3-launch"]  # search_docs is a retrieval tool in the map
    dumped = json.dumps([r.cases, r.outputs, r.warnings])
    assert "sk-lf-secret" not in dumped and "pk-lf-test" not in dumped
    assert case["trace"]["state_version"]["model"] == "model-name"  # from the second page


def test_session_pull_filters_on_the_session(monkeypatch):
    api = FakeAPI("page1.json", "page2.json")
    rows = fetch_observations(session_id="sess-12", opener=api, host=HOST, **keys())
    q = urllib.parse.parse_qs(urllib.parse.urlparse(api.requests[0].full_url).query)
    assert json.loads(q["filter"][0]) == [{"type": "string", "column": "sessionId", "operator": "=",
                                           "value": "sess-12"}]
    assert api.requests[0].full_url.startswith(HOST + "/api/public/v2/observations?")
    assert len(rows) == 3 and all(r["sessionId"] == "sess-12" for r in rows)


def test_missing_key_is_an_error_before_any_request(monkeypatch):
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    api = FakeAPI("page1.json")
    with pytest.raises(LangfuseAPIError, match="Set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY"):
        fetch_observations(trace_id="x", opener=api)
    assert api.requests == []
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-env")
    with pytest.raises(LangfuseAPIError, match="Set LANGFUSE_SECRET_KEY to pull"):
        fetch_observations(trace_id="x", opener=api)
    assert api.requests == []


def test_api_errors_never_show_the_keys():
    err = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None)
    with pytest.raises(LangfuseAPIError) as e:
        fetch_observations(trace_id="x", opener=FakeAPI(error=err), host=HOST, **keys())
    assert "401" in str(e.value) and "sk-lf-secret" not in str(e.value)


def test_pull_that_finds_nothing_says_why():
    api = FakeAPI("empty.json")
    with pytest.raises(LangfuseAPIError, match=r"no observations for trace old-1 between 2026-01-01T00:00:00Z "
                                               r"and 2026-03-01T00:00:00Z.*pass from_time"):
        importer().pull(trace_id="old-1", opener=api, from_time="2026-01-01T00:00:00Z",
                        to_time="2026-03-01T00:00:00Z", **keys())


def test_pull_needs_exactly_one_id():
    with pytest.raises(ValueError, match="exactly one"):
        fetch_observations(opener=FakeAPI(), **keys())
    with pytest.raises(ValueError, match="exactly one"):
        fetch_observations(trace_id="a", session_id="b", opener=FakeAPI(), **keys())


# Files

def test_folder_reads_every_file():
    r = run(FIX)
    assert r.traces_read == 1 + 4 + 1 + 1 + 1  # every file, including the api/ subfolder
    assert len(r.cases) == 5 and len(r.skipped) == 1


def test_malformed_input_names_the_file_and_item(tmp_path):
    (tmp_path / "noid.json").write_text(json.dumps({"id": "t1", "observations": [{"type": "SPAN"}]}))
    with pytest.raises(LangfuseFormatError, match=r"noid\.json: trace t1: observation 1 has no id"):
        list(importer().read(tmp_path / "noid.json"))
    (tmp_path / "other.json").write_text(json.dumps([{"name": "x"}]))
    with pytest.raises(LangfuseFormatError, match=r"other\.json, item 1: not a Langfuse trace"):
        list(importer().read(tmp_path / "other.json"))
    (tmp_path / "lines.jsonl").write_text(json.dumps({"id": "t2", "observations": []}) + "\n{oops\n")
    with pytest.raises(LangfuseFormatError, match=r"lines\.jsonl, line 2: not valid JSON"):
        list(importer().read(tmp_path / "lines.jsonl"))

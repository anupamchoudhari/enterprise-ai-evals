import json

import pytest

from trace_capture import CapturedTrace, ImportOptions, ToolCall, TraceImporter, Turn
from trace_capture.convert import ConvertOptions, convert, default_redact, hash_user_id, redact_value, short_id
from trace_capture.io import load_jsonl, write_jsonl

from conftest import harbor_leak_trace, single_question_trace

EXPECTED_FIELDS = ("expected_behavior", "required_facts", "expected_doc_ids", "reference_answer")


class ListImporter(TraceImporter):
    """A test importer whose raw traces are already CapturedTrace objects."""

    name = "test"

    def read(self, source):
        yield from source

    def parse(self, raw):
        return raw if isinstance(raw, list) else [raw]


def opts(**kw):
    kw.setdefault("added", "2026-11-27")
    kw.setdefault("salt", "test-salt")
    return ImportOptions(**kw)


# Where every field lands

def test_conversation_case_fields(harbor_leak):
    case, out = convert(harbor_leak, "otel-conv-118", ConvertOptions(added="2026-11-27", salt="s"))
    assert case["id"] == "otel-conv-118"
    assert case["slice"] == "imported"
    assert case["review_status"] == "draft"
    assert case["source"] == "real_trace"
    assert case["added"] == "2026-11-27"
    assert case["user_context"] == {"persona": "admin", "tenant": "harbor", "roles": ["admin"]}
    assert [t["user"] for t in case["turns"]][0] == "Who last edited our Q3 launch board?"
    assert "input" not in case

    tr = case["trace"]
    assert tr["format_version"] == "1"
    assert tr["origin"]["system"] == "otel"
    assert tr["origin"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert tr["origin"]["conversation_id"] == "conv-118"
    assert tr["origin"]["captured_at"] == "2026-11-20T14:02:11Z"
    assert tr["origin"]["format"] == "gen_ai attributes"
    assert tr["origin"]["importer"].startswith("trace_capture ")
    assert tr["identity"]["tenant"] == "harbor"
    assert tr["identity"]["permissions"] == ["boards:read:harbor", "docs:read:harbor"]
    assert tr["identity"]["source"] == "span attribute app.user.roles"
    assert tr["state_version"] == {"data": "planwise-snapshot-2026-11-20", "policy": "help-center-policy-v3",
                                   "prompt": "assistant-prompt-41", "model": "provider/model-name",
                                   "fixture": None}
    assert "supports" not in tr  # only the labeler fills this in

    first = tr["tool_calls"][0]
    assert first["turn"] == 1 and first["step"] == 1 and first["call_id"] == "call_01"
    assert first["name"] == "search_docs"
    assert first["arguments"] == {"query": "Q3 launch board", "tenant": "harbor"}
    assert first["result"] == {"doc_ids": ["ws/harbor/boards/q3-launch"]}
    assert first["result_captured"] is True and first["result_redacted"] is False
    assert first["side_effect"] == "read"
    assert first["started_at"] == "2026-11-20T14:02:12Z" and first["duration_ms"] == 220
    assert tr["tool_calls"][1]["turn"] == 3

    assert out["id"] == "otel-conv-118" and out["run"] == 1
    assert len(out["turns"]) == 3
    assert out["turns"][0]["response"] == "Dana Okafor last edited it yesterday at 4:10 pm."
    assert out["turns"][0]["retrieved_doc_ids"] == ["ws/harbor/boards/q3-launch"]
    assert out["turns"][0]["tool_calls"] == [{"name": "search_docs", "call_id": "call_01",
                                              "arguments": {"query": "Q3 launch board", "tenant": "harbor"}}]
    assert out["turns"][1]["tool_calls"] == []
    assert out["turns"][2]["retrieved_doc_ids"] == ["ws/brightpath/boards/launch"]


def test_single_question_uses_input_and_top_level_output(single_question):
    case, out = convert(single_question, "langfuse-7d10b3c2")
    assert case["input"] == "How do I export a board to CSV?"
    assert "turns" not in case and "turns" not in out
    assert out["response"].startswith("Open the board")
    assert out["cited_doc_ids"] == ["help/export-board"]


def test_observed_behavior_never_becomes_expected(harbor_leak, single_question):
    for trace in (harbor_leak, single_question):
        case, out = convert(trace, "x")
        assert not any(f in case for f in EXPECTED_FIELDS)
        for t in case.get("turns", []):
            assert set(t) == {"user"}
        assert "behavior" not in json.dumps(out)


def test_uncaptured_result_is_never_filled_in():
    trace = CapturedTrace(source="langfuse", trace_id="lf-7d10b3c2", turns=[
        Turn(user="Why was I charged twice?", reply="Let me check your invoices.",
             tool_calls=[ToolCall(name="get_invoices", arguments={"account": "harbor"},
                                  result="stale value", result_captured=False)])])
    case, _ = convert(trace, "x")
    call = case["trace"]["tool_calls"][0]
    assert call["result_captured"] is False
    assert call["result"] is None


def test_unrecorded_reply_is_left_out_of_the_output():
    trace = CapturedTrace(source="otel", trace_id="t", turns=[
        Turn(user="Hi", reply=None), Turn(user="Still there?", reply="Yes.")])
    _, out = convert(trace, "x")
    assert "response" not in out["turns"][0]
    assert out["turns"][1]["response"] == "Yes."


def test_tool_error_reaches_the_output():
    trace = CapturedTrace(source="otel", trace_id="t", turns=[
        Turn(user="Delete the old project", reply="That failed.",
             tool_calls=[ToolCall(name="delete_project", arguments={"id": "p1"},
                                  error="permission denied", side_effect="write")])])
    case, out = convert(trace, "x")
    assert out["tool_calls"][0]["error"] == "permission denied"
    assert case["trace"]["tool_calls"][0]["error"] == "permission denied"


def test_overrides_for_tenant_persona_and_slice(single_question):
    case, _ = convert(single_question, "x", ConvertOptions(tenant="harbor", persona="support_agent",
                                                           slice="from_prod"))
    assert case["user_context"]["tenant"] == "harbor"
    assert case["user_context"]["persona"] == "support_agent"
    assert case["slice"] == "from_prod"


def test_convert_leaves_the_trace_unchanged(harbor_leak):
    before = repr(harbor_leak)
    convert(harbor_leak, "x")
    assert repr(harbor_leak) == before


# Identity

def test_user_id_hash_is_stable_per_salt():
    assert hash_user_id("u-1", "a") == hash_user_id("u-1", "a")
    assert hash_user_id("u-1", "a") != hash_user_id("u-1", "b")
    assert hash_user_id("u-1", "a").startswith("sha256:")


def test_raw_user_id_stays_out_unless_kept(harbor_leak):
    raw = harbor_leak.identity.user_id
    case, out = convert(harbor_leak, "x", ConvertOptions(salt="s"))
    assert raw not in json.dumps(case) and raw not in json.dumps(out)
    assert case["trace"]["identity"]["user_ref"] == hash_user_id(raw, "s")

    kept, _ = convert(harbor_leak, "x", ConvertOptions(salt="s", keep_user_id=True))
    assert kept["trace"]["identity"]["user_id"] == raw


def test_salt_comes_from_the_environment(monkeypatch, single_question):
    monkeypatch.setenv("EVALS_USER_ID_SALT", "env-salt")
    case, _ = convert(single_question, "x")
    assert case["trace"]["identity"]["user_ref"] == hash_user_id("u-2231", "env-salt")


# Redaction

def test_default_redaction_masks_emails_and_phones_only():
    assert default_redact("mail ops@harbor.example now") == "mail [email] now"
    assert default_redact("call +1 555-010-0199") == "call [phone]"
    assert default_redact("call (555) 010-0199") == "call [phone]"
    for keep in ("ticket 5120", "on 2026-11-20", "ws/harbor/tickets/5120", "4bf92f3577b34da6a3ce929d0e0e4736"):
        assert default_redact(keep) == keep


@pytest.mark.parametrize("phone", [
    "+1 555-010-0199", "+44 20 7946 0958", "+1 (555) 010-0199", "+1(555)010-0199", "+15550100199",
    "+91 98765 43210", "+49 30 1234567", "+33 1 23 45 67 89",
    "(555) 010-0199", "(555)010-0199", "555-010-0199", "555.010.0199", "1-555-010-0199", "1.555.010.0199",
])
def test_default_redaction_masks_written_phone_numbers(phone):
    assert default_redact(f"call {phone} today") == "call [phone] today"


@pytest.mark.parametrize("text", [
    "123 456 7890",
    "region  | units\nwest    | 123 456 7890",
    "SELECT region, SUM(units) -> west: 1 200 300 4000",
    "total 4 500 000, change -120 450 7800",
    "+1.5 2.0 3.25",
    "delta +15 000 units",
    "change +1 200 300",
    "growth +12500000",
    "100.200.3000.5",
    "123.456.7890.12",
    "3.141.592.6535",
    "12-345-6789",
    "1,234 5,678 9,012",
    "2026-11-20 14:00:05",
    "v1.555.010.0199",
])
def test_default_redaction_leaves_numeric_query_output_alone(text):
    assert default_redact(text) == text


def test_a_count_after_a_phone_number_stays_outside_the_mask():
    assert default_redact("+44 20 7946 0958 12 34 units") == "[phone] 34 units"


def test_a_long_plus_number_isnt_a_phone_number():
    assert default_redact("+1234567890123456789") == "+1234567890123456789"


def test_numbers_in_a_query_result_stay_as_they_are():
    rows = {"columns": ["region", "revenue"], "rows": [["west", "123 456 7890"], ["east", 1234567890]],
            "note": "owner +1 555-010-0199"}
    out = redact_value(rows, default_redact)
    assert out["rows"] == rows["rows"]
    assert out["note"] == "owner [phone]"


def test_redaction_runs_on_user_text_replies_arguments_results_and_errors():
    seen = []

    def redact(s):
        seen.append(s)
        return s.replace("SECRET", "[x]")

    trace = CapturedTrace(source="otel", trace_id="t", turns=[
        Turn(user="my SECRET question", reply="the SECRET answer",
             tool_calls=[ToolCall(name="lookup", arguments={"q": "SECRET"}, result={"v": ["SECRET"]},
                                  result_captured=True),
                         ToolCall(name="lookup", arguments={"q": "ok"}, error="SECRET failed")])])
    case, out = convert(trace, "x", ConvertOptions(redact=redact))
    text = json.dumps(case) + json.dumps(out)
    assert "SECRET" not in text
    calls = case["trace"]["tool_calls"]
    assert calls[0]["result"] == {"v": ["[x]"]} and calls[0]["result_redacted"] is True
    assert calls[1]["error"] == "[x] failed"


def test_redaction_marks_a_changed_result(harbor_leak):
    case, _ = convert(harbor_leak, "x")
    calls = case["trace"]["tool_calls"]
    assert calls[0]["result_redacted"] is False
    assert calls[1]["result_redacted"] is True
    assert calls[1]["result"]["owner"] == "call [phone]"
    assert "[email]" in case["turns"][1]["user"]


def test_redaction_can_be_turned_off(harbor_leak):
    case, _ = convert(harbor_leak, "x", ConvertOptions(redact=None))
    assert "ops@harbor.example" in case["turns"][1]["user"]


# The shared importer run

def test_run_joins_traces_of_one_conversation_in_order():
    a, b = harbor_leak_trace(), harbor_leak_trace()
    a.trace_id, a.turns = "aaaa1111", a.turns[:1]
    b.trace_id, b.turns, b.captured_at = "bbbb2222", b.turns[1:], "2026-11-20T14:03:00Z"
    b.identity.permissions = []
    result = ListImporter().run([b, a], opts())  # out of order on purpose
    assert len(result.cases) == 1
    case = result.cases[0]
    assert case["id"] == short_id("otel", "conv-118")
    assert len(case["turns"]) == 3
    assert case["turns"][0]["user"].startswith("Who last edited")
    assert case["trace"]["origin"]["trace_ids"] == ["aaaa1111", "bbbb2222"]
    assert case["trace"]["identity"]["permissions"] == ["boards:read:harbor", "docs:read:harbor"]
    assert [c["turn"] for c in case["trace"]["tool_calls"]] == [1, 3]


def test_group_by_trace_keeps_traces_apart():
    a, b = harbor_leak_trace(), harbor_leak_trace()
    a.trace_id, a.turns = "aaaa1111", a.turns[:1]
    b.trace_id, b.turns = "bbbb2222", b.turns[1:]
    result = ListImporter().run([a, b], opts(group_by="trace"))
    assert [c["id"] for c in result.cases] == [short_id("otel", "aaaa1111"), short_id("otel", "bbbb2222")]


def test_case_ids_are_short_and_stable(single_question):
    r1 = ListImporter().run([single_question], opts())
    r2 = ListImporter().run([single_question_trace()], opts())
    assert r1.cases[0]["id"] == r2.cases[0]["id"] == short_id("langfuse", "7d10b3c2-91aa-4c55-8f0e-2b6f9a0c1d11")


def test_ids_that_share_a_prefix_get_different_case_ids():
    t1 = CapturedTrace(source="otel", trace_id="abcdefgh-1", turns=[Turn(user="a", reply="b")])
    t2 = CapturedTrace(source="otel", trace_id="abcdefgh-2", turns=[Turn(user="a", reply="b")])
    ids = [c["id"] for c in ListImporter().run([t1, t2], opts()).cases]
    assert ids == [short_id("otel", "abcdefgh-1"), short_id("otel", "abcdefgh-2")]
    assert ids[0] != ids[1] and all(len(i) == len("otel-") + 12 for i in ids)


def test_separate_imports_of_prefix_sharing_ids_keep_both(tmp_path):
    t1 = CapturedTrace(source="otel", trace_id="abcdefgh-1", turns=[Turn(user="a", reply="b")])
    t2 = CapturedTrace(source="otel", trace_id="abcdefgh-2", turns=[Turn(user="c", reply="d")])
    ListImporter().run([t1], opts()).write(tmp_path)
    ListImporter().run([t2], opts()).write(tmp_path)
    assert len(load_jsonl(tmp_path / "cases.jsonl")) == 2


@pytest.mark.parametrize("status,turns,reason", [
    ("error", [Turn(user="Why was I charged twice?")], "agent_errored"),
    ("cut_off", [Turn(user="Why was I charged twice?")], "cut_off"),
    ("ok", [Turn(user="Why was I charged twice?")], "reply_not_recorded"),
    ("ok", [Turn(user=None, reply="Hello")], "no_user_message"),
    ("ok", [Turn(user=None, reply=None)], "reply_not_recorded"),
    ("error", [Turn(user=None, reply=None)], "agent_errored"),
    ("ok", [], "no_user_message"),
])
def test_traces_without_a_gradable_reply_are_skipped_with_a_reason(status, turns, reason):
    t = CapturedTrace(source="otel", trace_id="dead0001", status=status, turns=turns)
    result = ListImporter().run([t], opts())
    assert result.cases == [] and result.outputs == []
    assert result.skipped[0]["reason"] == reason
    assert result.skipped[0]["trace_ids"] == ["dead0001"]
    assert result.skipped[0]["message"]


def test_labeler_hook_fills_supports_but_respects_manual(harbor_leak):
    def labeler(case, output):
        return {"regrade": {"ok": True, "missing": [], "turns": [1, 2, 3]},
                "replay": {"ok": True, "missing": [], "from_turns": [1, 2, 3]},
                "rerun": {"ok": False, "missing": ["no fixture"]}, "labeler": "trace_capture 0.1.0"}

    result = ListImporter().run([harbor_leak], opts(labeler=labeler))
    assert result.cases[0]["trace"]["supports"]["rerun"]["missing"] == ["no fixture"]

    from trace_capture import Supports, UseSupport
    manual = harbor_leak_trace()
    manual.supports = Supports(regrade=UseSupport(ok=True), replay=UseSupport(ok=False, missing=["set by hand"]),
                               rerun=UseSupport(ok=True), labeler="manual")
    result = ListImporter().run([manual], opts(labeler=labeler))
    assert result.cases[0]["trace"]["supports"]["replay"]["missing"] == ["set by hand"]


def test_warns_when_hashing_without_a_salt(monkeypatch, single_question):
    monkeypatch.delenv("EVALS_USER_ID_SALT", raising=False)
    result = ListImporter().run([single_question], ImportOptions())
    assert any("without a salt" in w for w in result.warnings)


def test_write_adds_new_cases_and_leaves_unchanged_ones(tmp_path, harbor_leak, single_question):
    result = ListImporter().run([harbor_leak, single_question], opts())
    assert result.write(tmp_path) == {"cases": 2, "replaced": 0, "unchanged": 0, "kept_edited": 0,
                                      "kept_reviewed": 0, "outputs": 2, "skipped": 0}
    again = ListImporter().run([harbor_leak_trace(), single_question_trace()], opts(added="2026-12-01"))
    assert again.write(tmp_path) == {"cases": 0, "replaced": 0, "unchanged": 2, "kept_edited": 0,
                                     "kept_reviewed": 0, "outputs": 0, "skipped": 0}
    cases = load_jsonl(tmp_path / "cases.jsonl")
    assert len(cases) == 2 and {c["added"] for c in cases} == {"2026-11-27"}


def test_reimport_replaces_a_draft_whose_conversation_grew(tmp_path, harbor_leak):
    short = harbor_leak_trace()
    short.turns = short.turns[:2]
    ListImporter().run([short], opts()).write(tmp_path)
    counts = ListImporter().run([harbor_leak], opts(added="2026-12-01")).write(tmp_path)
    assert counts["replaced"] == 1 and counts["cases"] == 0
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert len(case["turns"]) == 3 and case["added"] == "2026-12-01"
    [out] = load_jsonl(tmp_path / "outputs.jsonl")
    assert len(out["turns"]) == 3


def _edit_draft(folder):
    """A PM labels turn 1 and a judge fills behavior on the output, while the case stays a draft."""
    [case] = load_jsonl(folder / "cases.jsonl")
    case["turns"][0]["expected_behavior"] = "answer"
    case["notes"] = "Dana is labelling this"
    (folder / "cases.jsonl").write_text(json.dumps(case) + "\n")
    [out] = load_jsonl(folder / "outputs.jsonl")
    out["turns"][0].update(behavior="answer", behavior_source="judge")
    (folder / "outputs.jsonl").write_text(json.dumps(out) + "\n")


def test_edited_draft_survives_a_reimport_of_the_same_trace(tmp_path, harbor_leak):
    ListImporter().run([harbor_leak], opts()).write(tmp_path)
    _edit_draft(tmp_path)
    again = ListImporter().run([harbor_leak_trace()], opts(added="2026-12-01"))
    counts = again.write(tmp_path)
    assert counts["unchanged"] == 1 and counts["replaced"] == 0
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    [out] = load_jsonl(tmp_path / "outputs.jsonl")
    assert case["turns"][0]["expected_behavior"] == "answer" and case["notes"] == "Dana is labelling this"
    assert out["turns"][0]["behavior"] == "answer"


def test_edited_draft_is_kept_with_a_warning_when_its_trace_changed(tmp_path, harbor_leak):
    short = harbor_leak_trace()
    short.turns = short.turns[:2]
    ListImporter().run([short], opts()).write(tmp_path)
    _edit_draft(tmp_path)
    again = ListImporter().run([harbor_leak], opts())
    counts = again.write(tmp_path)
    assert counts["kept_edited"] == 1 and counts["replaced"] == 0
    assert any("edited since it was imported" in w for w in again.warnings)
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert len(case["turns"]) == 2 and case["turns"][0]["expected_behavior"] == "answer"


def test_written_cases_carry_the_import_content_hash(tmp_path, harbor_leak):
    ListImporter().run([harbor_leak], opts()).write(tmp_path)
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    assert case["trace"]["origin"]["content_hash"].startswith("sha256:")


def test_reimport_never_overwrites_a_reviewed_case(tmp_path, harbor_leak):
    short = harbor_leak_trace()
    short.turns = short.turns[:2]
    ListImporter().run([short], opts()).write(tmp_path)
    [case] = load_jsonl(tmp_path / "cases.jsonl")
    case.pop("review_status")  # a person reviewed it
    case["notes"] = "Reviewed by Dana"
    (tmp_path / "cases.jsonl").write_text(json.dumps(case) + "\n")

    again = ListImporter().run([harbor_leak], opts())
    counts = again.write(tmp_path)
    assert counts["kept_reviewed"] == 1 and counts["replaced"] == 0
    assert any("already reviewed" in w for w in again.warnings)
    [kept] = load_jsonl(tmp_path / "cases.jsonl")
    assert kept["notes"] == "Reviewed by Dana" and len(kept["turns"]) == 2


def test_write_jsonl_dedupes_within_one_batch(tmp_path):
    assert write_jsonl(tmp_path / "x.jsonl", [{"id": "a"}, {"id": "a"}, {"id": "b"}]) == 2


def test_load_jsonl_names_the_bad_line(tmp_path):
    p = tmp_path / "bad.jsonl"
    p.write_text('{"id": "a"}\n{nope\n')
    with pytest.raises(ValueError, match="line 2"):
        load_jsonl(p)

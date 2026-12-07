"""The labeler: one table row per rule, plus manual overrides and the fixtures manifest."""
import copy

import pytest

from trace_capture import ImportOptions
from trace_capture.labeler import Fixtures, label_supports, load_fixtures, make_labeler, relabel

from conftest import harbor_leak_trace
from test_convert import ListImporter

DATA = "planwise-snapshot-2026-11-20"
FIXTURES = Fixtures(restores={DATA: "fixtures/planwise.sql"}, sandboxed_tools={"create_board"})


def call(turn, name="search_docs", side_effect="read", result=True, error=None, arguments=None, **extra):
    c = {"turn": turn, "step": 1, "call_id": f"call_{turn}", "name": name,
         "arguments": {"query": "q"} if arguments is None else arguments,
         "result": {"doc_ids": ["ws/harbor/x"]} if result else None, "result_captured": bool(result),
         "result_redacted": False, "error": error, "side_effect": side_effect}
    c.update(extra)
    return c


def make(n_turns=3, replies=None, users=None, calls=(), tenant="harbor", roles=("admin",),
         permissions=("boards:read:harbor",), data=DATA, fixture=None, **case_extra):
    replies = replies if replies is not None else [f"reply {i}" for i in range(1, n_turns + 1)]
    users = users if users is not None else [f"question {i}" for i in range(1, n_turns + 1)]
    case = {"id": "otel-test", "review_status": "draft",
            "turns": [{"user": u} if u is not None else {} for u in users],
            "trace": {"format_version": "1", "origin": {"system": "otel"},
                      "identity": {"tenant": tenant, "roles": list(roles), "permissions": list(permissions)},
                      "state_version": {"data": data, "fixture": fixture},
                      "tool_calls": list(calls)}}
    case.update(case_extra)
    out = {"id": "otel-test", "run": 1,
           "turns": [{"response": r} if r is not None else {} for r in replies]}
    if n_turns == 1:
        case.pop("turns")
        case["input"] = users[0]
        out = {"id": "otel-test", "run": 1, **out["turns"][0]}
    return case, out


def test_everything_present_supports_all_three():
    case, out = make(calls=[call(1), call(3)])
    s = label_supports(case, out, FIXTURES)
    assert s["regrade"] == {"ok": True, "missing": [], "turns": [1, 2, 3]}
    assert s["replay"] == {"ok": True, "missing": [], "from_turns": [1, 2, 3]}
    assert s["rerun"]["ok"] and s["rerun"]["missing"] == [] and "on paper" in s["rerun"]["note"]
    assert s["labeler"].startswith("trace_capture ")


def test_single_question_reads_input_and_flat_output():
    case, out = make(n_turns=1)
    s = label_supports(case, out, FIXTURES)
    assert s["regrade"]["turns"] == [1] and s["replay"]["from_turns"] == [1] and s["rerun"]["ok"]


def test_regrade_lists_only_turns_with_a_saved_reply():
    case, out = make(replies=["a", None, "c"])
    s = label_supports(case, out)
    assert s["regrade"]["ok"] is False and s["regrade"]["turns"] == [1, 3]
    assert "turn 2: reply not recorded" in s["regrade"]["missing"][0]


def test_missing_tool_result_on_turn_1_allows_replay_from_turn_2():
    case, out = make(calls=[call(1, result=False)])
    s = label_supports(case, out)
    assert s["replay"]["ok"] and s["replay"]["from_turns"] == [2, 3]
    assert any("turn 1 search_docs: result wasn't recorded" in m for m in s["replay"]["missing"])


def test_a_tool_error_counts_as_servable():
    case, out = make(calls=[call(2, result=False, error="timeout")])
    assert label_supports(case, out)["replay"]["from_turns"] == [1, 2, 3]


def test_missing_tool_result_on_the_last_turn_blocks_every_turn():
    case, out = make(calls=[call(3, result=False)])
    s = label_supports(case, out)
    assert s["replay"] == {"ok": False, "from_turns": [], "missing": s["replay"]["missing"]}


def test_missing_arguments_block_replay():
    case, out = make(calls=[call(2, arguments=None)])
    case["trace"]["tool_calls"][0]["arguments"] = None
    s = label_supports(case, out)
    assert s["replay"]["from_turns"] == [3]
    assert any("arguments weren't recorded" in m for m in s["replay"]["missing"])


def test_unknown_side_effect_blocks_replay_up_to_that_turn():
    case, out = make(calls=[call(2, side_effect="unknown")])
    s = label_supports(case, out)
    assert s["replay"]["from_turns"] == [3]
    assert any("side effect unknown" in m for m in s["replay"]["missing"])


def test_missing_reply_breaks_the_history_for_later_turns():
    case, out = make(replies=["a", None, "c"])
    s = label_supports(case, out)
    assert s["replay"]["from_turns"] == [1, 2]
    assert any("turn 2: reply not recorded, so later turns" in m for m in s["replay"]["missing"])


@pytest.mark.parametrize("identity,gap", [
    ({"tenant": None}, "tenant"),
    ({"roles": (), "permissions": ()}, "roles or permissions"),
])
def test_replay_needs_tenant_and_roles_or_permissions(identity, gap):
    case, out = make(**identity)
    s = label_supports(case, out)
    assert s["replay"]["ok"] is False and s["replay"]["from_turns"] == []
    assert any(m.startswith(gap) for m in s["replay"]["missing"])


def test_permissions_alone_are_enough_for_replay():
    case, out = make(roles=())
    assert label_supports(case, out)["replay"]["from_turns"] == [1, 2, 3]


@pytest.mark.parametrize("flag,words", [
    ({"result_redacted": True}, "redacted"),
    ({"result_serialized": "<Board q3>"}, "saved as text only"),
    ({"result_truncated": True}, "cut to fit"),
])
def test_redacted_serialized_and_truncated_results_count_with_a_note(flag, words):
    case, out = make(calls=[call(1, **flag)])
    s = label_supports(case, out)
    assert s["replay"]["from_turns"] == [1, 2, 3]
    assert any(words in m for m in s["replay"]["missing"])


def test_rerun_without_replay_when_content_capture_was_off():
    """No replies and no tool results, but permissions, a snapshot and sandboxed writes: rerun only."""
    case, out = make(replies=[None, None, None], calls=[call(1, name="create_board", side_effect="write", result=False)])
    s = label_supports(case, out, FIXTURES)
    assert s["regrade"]["ok"] is False and s["replay"]["ok"] is False
    assert s["rerun"]["ok"] is True


@pytest.mark.parametrize("change,gap", [
    ({"permissions": ()}, "permissions"),
    ({"data": None}, "data version"),
    ({"data": "other-snapshot"}, "a restorable fixture for data version other-snapshot"),
])
def test_rerun_gaps(change, gap):
    case, out = make(**change)
    s = label_supports(case, out, FIXTURES)
    assert s["rerun"]["ok"] is False and any(m.startswith(gap) for m in s["rerun"]["missing"])


def test_fixture_on_the_case_counts_without_a_manifest():
    case, out = make(fixture="fixtures/planwise.sql")
    assert label_supports(case, out)["rerun"]["ok"]


def test_rerun_needs_write_tools_sandboxed():
    case, out = make(calls=[call(1, name="delete_project", side_effect="write")])
    s = label_supports(case, out, FIXTURES)
    assert s["rerun"]["ok"] is False
    assert "delete_project" in s["rerun"]["missing"][0]


def test_rerun_needs_user_messages_or_a_simulated_user():
    case, out = make(users=["q1", None, "q3"])
    assert label_supports(case, out, FIXTURES)["rerun"]["ok"] is False
    case, out = make(users=["q1", None, "q3"], simulated_user={"persona": "admin"})
    assert label_supports(case, out, FIXTURES)["rerun"]["ok"] is True


def test_labeler_never_changes_case_or_output():
    case, out = make(calls=[call(1)])
    before = copy.deepcopy((case, out))
    label_supports(case, out, FIXTURES)
    assert (case, out) == before


def test_fixtures_manifest_reads_and_rejects_typos(tmp_path):
    p = tmp_path / "f.yaml"
    p.write_text(f"fixtures:\n  - data_version: {DATA}\n    restore: x.sql\nsandboxed_tools: [create_board]\n")
    f = load_fixtures(p)
    assert f.restores == {DATA: "x.sql"} and f.sandboxed_tools == {"create_board"}
    p.write_text("fixture: []\n")
    with pytest.raises(ValueError, match="Unknown keys"):
        load_fixtures(p)
    p.write_text(f"fixtures:\n  - data_version: {DATA}\n")
    with pytest.raises(ValueError, match="restore"):
        load_fixtures(p)


def test_import_hook_labels_and_keeps_manual_uses():
    result = ListImporter().run([harbor_leak_trace()], ImportOptions(salt="s", labeler=make_labeler(FIXTURES)))
    s = result.cases[0]["trace"]["supports"]
    assert s["labeler"] != "manual" and s["regrade"]["ok"]

    case, out = make()
    manual = {"regrade": {"ok": False, "missing": ["set by hand"]}, "replay": {"ok": False, "missing": []},
              "rerun": {"ok": False, "missing": []}, "labeler": "manual"}
    case["trace"]["supports"] = manual
    other, _ = make()
    assert relabel([case, other], [out], FIXTURES) == 1
    assert case["trace"]["supports"] == manual
    assert other["trace"]["supports"]["rerun"]["ok"]

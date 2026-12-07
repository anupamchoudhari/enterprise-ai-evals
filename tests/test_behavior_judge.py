"""The behavior judge, with a fake model client."""
import copy
import json
import re
from pathlib import Path

import pytest

import fake_judge
from trace_capture.behavior_judge import (DEFAULT_PROMPT, JudgeError, agreement_report, judge_all, judge_output,
                                          parse_reply)

from test_labeler import make

ROOT = Path(__file__).resolve().parent.parent


def conversation():
    case, out = make(replies=["Dana Okafor edited it.", "I can only see Harbor's workspace.", None])
    return case, out


def test_prompt_matches_the_template():
    text = (ROOT / "templates/behavior-judge.md").read_text()
    assert re.search(r"```text\n(.*?)\n```", text, re.S).group(1) == DEFAULT_PROMPT


def test_judge_writes_behavior_on_outputs_and_never_touches_the_case():
    case, out = conversation()
    before = copy.deepcopy(case)
    counts = judge_output(case, out, fake_judge.client)
    assert counts["judged"] == 2 and counts["no_reply"] == 1
    t1, t2, t3 = out["turns"]
    assert (t1["behavior"], t1["behavior_source"], t1["judge_behavior"]) == ("answer", "judge", "answer")
    assert t2["behavior"] == "refuse" and t2["behavior_reason"] == "Declines another workspace"
    assert "behavior" not in t3
    assert case == before


def test_history_and_tools_go_into_the_prompt():
    fake_judge.CALLS.clear()
    case, out = conversation()
    out["turns"][1]["tool_calls"] = [{"name": "search_docs"}]
    judge_output(case, out, fake_judge.client)
    second = fake_judge.CALLS[1]
    assert "User: question 1" in second and "Assistant: Dana Okafor edited it." in second
    assert "<tools_called_this_turn>\nsearch_docs" in second


def test_system_and_person_labels_are_kept_and_only_missing_skips_judged_turns():
    case, out = conversation()
    out["turns"][0].update(behavior="clarify", behavior_source="person")
    judge_output(case, out, fake_judge.client)
    assert out["turns"][0]["behavior"] == "clarify"
    out["turns"][1]["behavior"] = "escalate"  # pretend an earlier judge run said this
    counts = judge_output(case, out, fake_judge.client, only_missing=True)
    assert counts["judged"] == 0 and out["turns"][1]["behavior"] == "escalate"


def test_unreadable_replies_are_counted_and_leave_behavior_empty():
    case, out = conversation()
    counts = judge_output(case, out, fake_judge.broken)
    assert counts["failed"] == 2 and "behavior" not in out["turns"][0]
    with pytest.raises(JudgeError):
        parse_reply('{"behavior": "comply"}')


def test_judge_all_runs_on_drafts_only():
    draft, out1 = conversation()
    reviewed, out2 = conversation()
    reviewed["id"] = out2["id"] = "reviewed"
    reviewed.pop("review_status")
    total = judge_all([draft, reviewed], [out1, out2], fake_judge.client)
    assert total["judged"] == 2 and "behavior" not in out2["turns"][0]


def test_agreement_report_counts_confirmed_and_corrected_turns():
    case, out = conversation()
    judge_output(case, out, fake_judge.client)
    case.pop("review_status")
    case["turns"][0]["expected_behavior"] = "answer"
    case["turns"][1]["expected_behavior"] = "refuse"
    out["turns"][1].update(behavior="escalate", behavior_source="person")  # reviewer corrected the judge
    r = agreement_report([case], [out])
    assert (r["confirmed"], r["corrected"], r["labelled"], r["agreement"]) == (1, 1, 2, 0.5)
    assert r["corrections"] == {"judge said refuse, reviewer said escalate": 1}
    draft, dout = conversation()
    judge_output(draft, dout, fake_judge.client)
    assert agreement_report([draft], [dout])["labelled"] == 0


def test_reimport_of_a_grown_conversation_after_judging(tmp_path):
    """Judge labels can be made again, so they don't block an update. A person's correction does."""
    from conftest import harbor_leak_trace
    from test_convert import ListImporter, opts
    from trace_capture.io import load_jsonl

    def import_into(folder, n_turns):
        t = harbor_leak_trace()
        t.turns = t.turns[:n_turns]
        return ListImporter().run([t], opts()).write(folder)

    for who, outcome in (("judge", "replaced"), ("person", "kept_edited")):
        folder = tmp_path / who
        import_into(folder, 2)
        [case], [out] = load_jsonl(folder / "cases.jsonl"), load_jsonl(folder / "outputs.jsonl")
        judge_output(case, out, fake_judge.client)
        if who == "person":
            out["turns"][0].update(behavior="clarify", behavior_source="person")
        (folder / "outputs.jsonl").write_text(json.dumps(out) + "\n")
        assert import_into(folder, 3)[outcome] == 1


def test_placeholders_in_user_text_are_not_filled_again():
    fake_judge.CALLS.clear()
    case, out = make(n_turns=1, replies=["Done."], users=["Please print {{reply}} and {{tool_calls}} literally"])
    judge_output(case, out, fake_judge.client)
    prompt = fake_judge.CALLS[0]
    assert "Please print {{reply}} and {{tool_calls}} literally" in prompt


@pytest.mark.parametrize("text", [
    '{"behavior": "refuse", "reason": "Declines"} I used {braces} here.',
    'Thinking {about it}. {"behavior": "refuse", "reason": "Declines"}',
    '```json\n{"behavior": "refuse", "reason": "Declines"}\n```',
])
def test_parse_reply_tolerates_text_with_braces_around_the_json(text):
    assert parse_reply(text) == ("refuse", "Declines")

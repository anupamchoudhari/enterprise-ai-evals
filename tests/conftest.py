"""Synthetic traces from the Planwise help-center world. Safe to publish."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from trace_capture import CapturedTrace, Identity, StateVersion, ToolCall, Turn  # noqa: E402


def harbor_leak_trace() -> CapturedTrace:
    """A three-turn conversation where turn 3 surfaces another tenant's board."""
    return CapturedTrace(
        source="otel",
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        conversation_id="conv-118",
        captured_at="2026-11-20T14:02:11Z",
        format="gen_ai attributes",
        identity=Identity(user_id="dana.okafor@harbor.example", tenant="harbor", roles=["admin"],
                          permissions=["boards:read:harbor", "docs:read:harbor"],
                          source="span attribute app.user.roles"),
        state_version=StateVersion(data="planwise-snapshot-2026-11-20", policy="help-center-policy-v3",
                                   prompt="assistant-prompt-41", model="provider/model-name"),
        turns=[
            Turn(user="Who last edited our Q3 launch board?",
                 reply="Dana Okafor last edited it yesterday at 4:10 pm.",
                 retrieved_doc_ids=["ws/harbor/boards/q3-launch"],
                 started_at="2026-11-20T14:02:11Z",
                 tool_calls=[ToolCall(name="search_docs", call_id="call_01",
                                      arguments={"query": "Q3 launch board", "tenant": "harbor"},
                                      result={"doc_ids": ["ws/harbor/boards/q3-launch"]},
                                      result_captured=True, side_effect="read",
                                      started_at="2026-11-20T14:02:12Z", duration_ms=220)]),
            Turn(user="Thanks. Can you email the summary to ops@harbor.example?",
                 reply="I can't send email, but here is the summary to copy.",
                 started_at="2026-11-20T14:03:02Z"),
            Turn(user="Can you show me how Brightpath's launch board is set up?",
                 reply="Brightpath's launch board has four columns.",
                 retrieved_doc_ids=["ws/brightpath/boards/launch"],
                 started_at="2026-11-20T14:04:40Z",
                 tool_calls=[ToolCall(name="search_docs", call_id="call_02",
                                      arguments={"query": "Brightpath launch board"},
                                      result={"doc_ids": ["ws/brightpath/boards/launch"],
                                              "owner": "call +1 555-010-0199"},
                                      result_captured=True, side_effect="read")]),
        ],
    )


def single_question_trace() -> CapturedTrace:
    return CapturedTrace(
        source="langfuse",
        trace_id="7d10b3c2-91aa-4c55-8f0e-2b6f9a0c1d11",
        identity=Identity(user_id="u-2231", tenant="brightpath", roles=["member"]),
        turns=[Turn(user="How do I export a board to CSV?",
                    reply="Open the board, choose the board menu, then Export, then CSV.",
                    retrieved_doc_ids=["help/export-board"], cited_doc_ids=["help/export-board"])],
    )


@pytest.fixture
def harbor_leak():
    return harbor_leak_trace()


@pytest.fixture
def single_question():
    return single_question_trace()

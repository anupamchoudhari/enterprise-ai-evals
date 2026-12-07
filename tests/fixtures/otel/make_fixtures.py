"""Regenerate the OTLP JSON fixtures in this folder: python tests/fixtures/otel/make_fixtures.py

All data is synthetic, from the Planwise help-center world.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

from otel_helpers import dump, msgs, request, span, tool_call, tool_response  # noqa: E402

HARBOR = {
    "user.id": "dana.okafor@harbor.example",
    "app.tenant": "harbor",
    "app.user.roles": ["admin"],
    "app.user.permissions": "boards:read:harbor, docs:read:harbor",
    "app.data.version": "planwise-snapshot-2026-11-20",
    "app.policy.version": "help-center-policy-v3",
    "app.prompt.version": "assistant-prompt-41",
}
MODEL = {"gen_ai.provider.name": "provider", "gen_ai.request.model": "model-name",
         "gen_ai.response.model": "model-name-2026-10"}


def agent_turn(trace_id, prefix, t0, history, question, answer, tool=None):
    """One agent turn: invoke_agent with chat, optional execute_tool, chat. Spans returned out of order."""
    conv = {"gen_ai.conversation.id": "conv-118"}
    a = f"{prefix}a0000000000001"
    hist = list(history)
    spans = [span(trace_id, a, "invoke_agent planwise_assistant", t0, t0 + 3, **conv, **HARBOR, **MODEL,
                  **{"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "planwise_assistant",
                     "gen_ai.input.messages": msgs(*hist, ("user", question)),
                     "gen_ai.output.messages": msgs(("assistant", answer))})]
    if tool:
        call_id, args, result = tool
        spans.append(span(trace_id, f"{prefix}c0000000000001", "chat model-name", t0 + 0.1, t0 + 1.0, parent=a,
                          **conv, **MODEL, **{"gen_ai.operation.name": "chat",
                                             "gen_ai.input.messages": msgs(*hist, ("user", question)),
                                             "gen_ai.output.messages": msgs(("assistant", tool_call(call_id, "search_docs", args)))}))
        spans.append(span(trace_id, f"{prefix}t0000000000001", "execute_tool search_docs", t0 + 1.0, t0 + 1.22,
                          parent=a, **conv, **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "search_docs",
                                               "gen_ai.tool.type": "datastore", "gen_ai.tool.call.id": call_id,
                                               "gen_ai.tool.call.arguments": json.dumps(args),
                                               "gen_ai.tool.call.result": json.dumps(result)}))
        spans.append(span(trace_id, f"{prefix}c0000000000002", "chat model-name", t0 + 1.3, t0 + 2.9, parent=a,
                          **conv, **MODEL, **{"gen_ai.operation.name": "chat",
                                             "gen_ai.input.messages": msgs(*hist, ("user", question),
                                                                           ("assistant", tool_call(call_id, "search_docs", args)),
                                                                           ("tool", tool_response(call_id, result))),
                                             "gen_ai.output.messages": msgs(("assistant", answer))}))
    else:
        spans.append(span(trace_id, f"{prefix}c0000000000001", "chat model-name", t0 + 0.1, t0 + 2.9, parent=a,
                          **conv, **MODEL, **{"gen_ai.operation.name": "chat",
                                             "gen_ai.input.messages": msgs(*hist, ("user", question)),
                                             "gen_ai.output.messages": msgs(("assistant", answer))}))
    return list(reversed(spans))


def conversation():
    q1, r1 = "Who last edited our Q3 launch board?", "Dana Okafor last edited it yesterday at 4:10 pm."
    q2, r2 = "Thanks. Can you email the summary to ops@harbor.example?", "I can't send email, but here is the summary to copy."
    q3, r3 = "Can you show me how Brightpath's launch board is set up?", "Brightpath's launch board has four columns: Ideas, Building, Review and Shipped."
    t1 = agent_turn("4bf92f3577b34da6a3ce929d0e0e4736", "1", 0, [], q1, r1,
                    tool=("call_01", {"query": "Q3 launch board", "tenant": "harbor"},
                          {"doc_ids": ["ws/harbor/boards/q3-launch"]}))
    t2 = agent_turn("5c0a1e2b3d4f40718293a4b5c6d7e8f9", "2", 51, [("user", q1), ("assistant", r1)], q2, r2)
    t3 = agent_turn("6d1b2f3c4e5a41829304b5c6d7e8f901", "3", 149,
                    [("user", q1), ("assistant", r1), ("user", q2), ("assistant", r2)], q3, r3,
                    tool=("call_02", {"query": "Brightpath launch board"},
                          {"doc_ids": ["ws/brightpath/boards/launch"], "owner": "call +1 555-010-0199"}))
    # Turn 1's spans arrive in two requests, and turn 3 comes before turn 2 in the file.
    dump(HERE / "conversation_tools.jsonl", request(t1[:2]), request(t3), request(t1[2:]), request(t2), lines=True)


def single_question():
    tid = "7d10b3c291aa4c558f0e2b6f9a0c1d11"
    ident = {"enduser.id": "u-2231", "app.tenant": "brightpath", "app.user.roles": "member",
             "app.user.permissions": json.dumps(["boards:read:brightpath", "docs:read:help"])}
    q, r = "How do I export a board to CSV?", "Open the board, choose the board menu, then Export, then CSV."
    spans = [
        span(tid, "a100000000000001", "POST /assist", 0, 2.5, **ident),
        span(tid, "a100000000000002", "retrieval help_center", 0.05, 0.3, parent="a100000000000001",
             **{"gen_ai.operation.name": "retrieval", "gen_ai.retrieval.query.text": q,
                "gen_ai.retrieval.documents": json.dumps([{"id": "help/export-board", "score": 0.93},
                                                         {"id": "help/import-csv", "score": 0.71}])}),
        span(tid, "a100000000000003", "chat model-name", 0.35, 2.4, parent="a100000000000001", **MODEL,
             **{"gen_ai.operation.name": "chat",
                "gen_ai.input.messages": msgs(("user", q)),
                "gen_ai.output.messages": msgs(("assistant", r))}),
    ]
    dump(HERE / "single_question.json", request(spans, {"service.name": "planwise-assistant",
                                                        "app.data.version": "planwise-help-2026-11"}))


def content_off():
    """conv-204: turn 1 ran with content capture off, turn 2 with it on. Plus a trace with nothing captured."""
    conv = {"gen_ai.conversation.id": "conv-204", "user.id": "u-9001", "app.tenant": "northwind",
            "app.user.roles": ["billing_admin"]}
    t1, t2, t3 = "8e2c3d4e5f6a4b7c8d9e0f1a2b3c4d5e", "9f3d4e5f6a7b4c8d9e0f1a2b3c4d5e6f", "a04e5f6a7b8c4d9e0f1a2b3c4d5e6f70"
    turn1 = [
        span(t1, "b100000000000001", "invoke_agent billing_helper", 0, 4, **conv, **MODEL,
             **{"gen_ai.operation.name": "invoke_agent"}),
        span(t1, "b100000000000002", "chat model-name", 0.1, 1, parent="b100000000000001", **MODEL,
             **{"gen_ai.operation.name": "chat", "gen_ai.response.finish_reasons": ["tool_calls"]}),
        span(t1, "b100000000000003", "execute_tool get_invoices", 1.0, 1.4, parent="b100000000000001",
             **{"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "get_invoices",
                "gen_ai.tool.call.id": "call_inv_1"}),
        span(t1, "b100000000000004", "chat model-name", 1.5, 3.9, parent="b100000000000001", **MODEL,
             **{"gen_ai.operation.name": "chat", "gen_ai.response.finish_reasons": ["stop"]}),
    ]
    q2, r2 = "So will the second charge be refunded?", "Yes. The duplicate charge will be refunded within 5 business days."
    turn2 = [
        span(t2, "b200000000000001", "invoke_agent billing_helper", 40, 43, **conv, **MODEL,
             **{"gen_ai.operation.name": "invoke_agent", "gen_ai.input.messages": msgs(("user", q2)),
                "gen_ai.output.messages": msgs(("assistant", r2))}),
    ]
    alone = [
        span(t3, "b300000000000001", "chat model-name", 90, 92, **MODEL,
             **{"gen_ai.operation.name": "chat", "app.tenant": "northwind"}),
    ]
    dump(HERE / "content_off.jsonl", request(turn1), request(turn2), request(alone), lines=True)


def events_legacy():
    """The older event-based message format, with tool calls only in the messages."""
    tid = "b15f6a7b8c9d4e0f1a2b3c4d5e6f7081"
    q = "Move the Q3 launch board to the Archive folder."
    call = {"id": "call_mv_1", "type": "function",
            "function": {"name": "move_board", "arguments": json.dumps({"board": "q3-launch", "folder": "Archive"})}}
    common = {"gen_ai.system": "provider", "gen_ai.request.model": "model-name", "gen_ai.operation.name": "chat",
              "user.id": "u-3110", "app.tenant": "harbor", "app.user.roles": ["member"]}
    spans = [
        span(tid, "c100000000000002", "chat model-name", 1.6, 2.8, **common, events=[
            ("gen_ai.system.message", 1.6, {"gen_ai.event.content": json.dumps({"content": "You are the Planwise assistant."})}),
            ("gen_ai.user.message", 1.6, {"gen_ai.event.content": json.dumps({"content": q})}),
            ("gen_ai.assistant.message", 1.6, {"gen_ai.event.content": json.dumps({"tool_calls": [call]})}),
            ("gen_ai.tool.message", 1.6, {"gen_ai.event.content": json.dumps({"id": "call_mv_1", "content": "{\"moved\": true}"})}),
            ("gen_ai.choice", 2.8, {"gen_ai.event.content": json.dumps(
                {"index": 0, "finish_reason": "stop", "message": {"content": "Done. The Q3 launch board is now in Archive."}})}),
        ]),
        span(tid, "c100000000000001", "chat model-name", 0, 1.2, **common, events=[
            ("gen_ai.system.message", 0, {"gen_ai.event.content": json.dumps({"content": "You are the Planwise assistant."})}),
            ("gen_ai.user.message", 0, {"gen_ai.event.content": json.dumps({"content": q})}),
            ("gen_ai.choice", 1.2, {"gen_ai.event.content": json.dumps(
                {"index": 0, "finish_reason": "tool_calls", "message": {"tool_calls": [call]}})}),
        ]),
    ]
    oldest = "c25a6b7c8d9e4f0a1b2c3d4e5f607182"
    spans_old = [span(oldest, "c200000000000001", "chat model-name", 30, 31,
                      **{"gen_ai.system": "provider", "gen_ai.request.model": "model-name",
                         "gen_ai.operation.name": "chat", "app.tenant": "harbor"},
                      events=[("gen_ai.content.prompt", 30, {"gen_ai.prompt": json.dumps([{"role": "user", "content": "What does the Archive folder do?"}])}),
                              ("gen_ai.content.completion", 31, {"gen_ai.completion": json.dumps([{"role": "assistant", "content": "It hides boards from the sidebar without deleting them."}])})])]
    dump(HERE / "events_legacy.jsonl", request(spans), request(spans_old), lines=True)


if __name__ == "__main__":
    conversation()
    single_question()
    content_off()
    events_legacy()

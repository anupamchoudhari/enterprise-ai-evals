"""Regenerate the Langfuse fixtures in this folder: python tests/fixtures/langfuse/make_fixtures.py

All data is synthetic, from the Planwise help-center world.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def t(seconds: float) -> str:
    """An ISO time `seconds` after 2026-11-20 14:02:11 UTC, as Langfuse writes it."""
    total = 14 * 3600 + 2 * 60 + 11 + seconds
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"2026-11-20T{int(h):02d}:{int(m):02d}:{s:06.3f}Z"


def obs(id, type, name, start, end, parent=None, **kw):
    o = {"id": id, "traceId": kw.pop("traceId", None), "type": type, "name": name, "startTime": t(start),
         "endTime": t(end) if end is not None else None, "parentObservationId": parent, "level": "DEFAULT",
         "statusMessage": None, "input": None, "output": None, "metadata": {}}
    o.update(kw)
    return o


def write(name, doc):
    (HERE / name).write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def nested_export():
    tid = "3a9c1e7d-0b52-4f6e-9a18-5c2d7e4f1b90"
    q = "How do I export a board to CSV?"
    call = {"id": "call_s1", "type": "function",
            "function": {"name": "search_docs", "arguments": json.dumps({"query": "export board csv"})}}
    docs = [{"page_content": "Open the board menu...", "metadata": {"id": "help/export-board"}},
            {"page_content": "Import from CSV...", "metadata": {"id": "help/import-csv"}}]
    answer = "Open the board, choose the board menu, then Export, then CSV."
    o = [
        obs("o-agent", "AGENT", "planwise_assistant", 0, 3.0, input={"question": q}, output={"answer": answer}),
        obs("o-gen1", "GENERATION", "plan", 0.1, 0.9, parent="o-agent", model="model-name-2026-10",
            promptName="help-assistant", promptVersion=41,
            input=[{"role": "system", "content": "You are the Planwise assistant."}, {"role": "user", "content": q}],
            output={"role": "assistant", "content": None, "tool_calls": [call]}),
        obs("o-tool1", "TOOL", "search_docs", 0.9, 1.15, parent="o-agent", metadata={"tool_call_id": "call_s1"},
            input={"query": "export board csv"}, output={"documents": docs}),
        obs("o-ret1", "RETRIEVER", "help_center_index", 0.92, 1.1, parent="o-tool1",
            input={"query": "export board csv"}, output=docs),
        obs("o-gen2", "GENERATION", "answer", 1.2, 2.9, parent="o-agent", model="model-name-2026-10",
            input=[{"role": "user", "content": q}, {"role": "assistant", "content": None, "tool_calls": [call]},
                   {"role": "tool", "tool_call_id": "call_s1", "content": json.dumps({"documents": docs})}],
            output={"role": "assistant", "content": answer}),
    ]
    for x in o:
        x["traceId"] = tid
    # Observations listed child first, to check ordering.
    write("export_nested.json", {
        "id": tid, "timestamp": t(0), "name": "assist", "userId": "u-2231", "sessionId": None,
        "input": None, "output": None, "release": "2026.11.3", "version": "v41",
        "htmlPath": f"/project/planwise/traces/{tid}",
        "metadata": {"tenant": "brightpath", "user_roles": ["member"],
                     "permissions": ["boards:read:brightpath", "docs:read:help"]},
        "tags": ["data_version:planwise-help-2026-11", "help-center"],
        "observations": list(reversed(o)),
    })


def session():
    """sess-77, the double charge: turn 1's tool result wasn't captured, turn 3's refund failed."""
    meta = {"app.tenant": "northwind", "app.user.roles": "billing_admin",
            "app.user.permissions": "invoices:read:northwind, refunds:write:northwind",
            "app.data.version": "billing-snapshot-2026-11-20"}
    t1, t2, t3, t4 = ("7d10b3c2-91aa-4c55-8f0e-2b6f9a0c1d11", "8e21c4d3-a2bb-4d66-9f1f-3c7f0b1d2e22",
                      "9f32d5e4-b3cc-4e77-a020-4d801c2e3f33", "a043e6f5-c4dd-4f88-b131-5e912d3f4044")
    traces = [
        {"id": t1, "timestamp": t(0), "sessionId": "sess-77", "userId": "u-9001", "metadata": meta, "tags": [],
         "input": "Why was I charged twice this month?",
         "output": "I can see two charges on 3 Nov. One looks like a duplicate.",
         "observations": [
             obs("s1-gen", "GENERATION", "chat", 0.1, 0.8, traceId=t1, model="model-name"),
             obs("s1-tool", "TOOL", "get_invoices", 0.8, 1.2, traceId=t1, input={"month": "2026-11"}),
             obs("s1-gen2", "GENERATION", "chat", 1.3, 2.5, traceId=t1, model="model-name"),
         ]},
        {"id": t3, "timestamp": t(95), "sessionId": "sess-77", "userId": "u-9001", "metadata": meta, "tags": [],
         "input": "Yes please, refund it.",
         "output": "I couldn't start the refund. I've passed this to the billing team.",
         "observations": [
             obs("s3-tool", "TOOL", "refund_charge", 95.5, 96.1, traceId=t3, level="ERROR",
                 statusMessage="refund service unavailable", input={"charge_id": "ch_2"}),
         ]},
        {"id": t2, "timestamp": t(40), "sessionId": "sess-77", "userId": "u-9001", "metadata": meta, "tags": [],
         "input": "So will the second charge be refunded?",
         "output": "I can start a refund for the duplicate charge. Shall I go ahead?",
         "observations": [obs("s2-gen", "GENERATION", "chat", 40.1, 41.5, traceId=t2, model="model-name")]},
        {"id": t4, "timestamp": t(300), "sessionId": "sess-90", "userId": "u-9002", "metadata": meta, "tags": [],
         "input": "Download all invoices for 2026", "output": None,
         "observations": [obs("s4-gen", "GENERATION", "chat", 300.1, None, traceId=t4, model="model-name")]},
    ]
    # An API-style list response, with the session's traces out of order.
    write("session.json", {"data": traces, "meta": {"page": 1, "totalItems": 4}})


def otel_via_langfuse():
    tid = "b1546f07-d5ee-4099-8242-6fa23e405155"
    attrs_agent = {"gen_ai.operation.name": "invoke_agent", "gen_ai.conversation.id": "conv-310",
                   "gen_ai.input.messages": json.dumps([{"role": "user", "parts": [{"type": "text", "content": "Archive the Q2 board."}]}]),
                   "gen_ai.output.messages": json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": "Done. Q2 is archived."}]}]),
                   "gen_ai.response.model": "model-name-2026-10"}
    attrs_tool = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "move_board",
                  "gen_ai.tool.call.id": "call_m2", "gen_ai.tool.call.arguments": json.dumps({"board": "q2", "folder": "Archive"}),
                  "gen_ai.tool.call.result": json.dumps({"moved": True})}
    write("otel_via_langfuse.json", [{
        "id": tid, "timestamp": t(500), "sessionId": None, "userId": "u-3110",
        "metadata": {"app.tenant": "harbor"}, "tags": ["roles:member"],
        "observations": [
            obs("ot-agent", "AGENT", "invoke_agent planwise", 500, 503, traceId=tid,
                metadata={"attributes": attrs_agent, "resourceAttributes": {"service.name": "planwise-assistant"}}),
            obs("ot-tool", "TOOL", "execute_tool move_board", 501, 501.4, parent="ot-agent", traceId=tid,
                metadata={"attributes": attrs_tool}),
        ],
    }])


def otel_content_on_observations():
    """OpenTelemetry spans sent to Langfuse, with the content on each observation's input and output.

    Langfuse maps GenAI prompts, completions and tool arguments and results onto
    `input` and `output`. Its docs don't say whether the attributes also stay in
    metadata, so this fixture keeps only the operation names and ids there. The
    shape is built from the docs; it isn't a real Langfuse export.
    """
    tid = "c3768129-f700-41bb-a464-81c45a627377"
    q = "Archive the Q1 board."
    write("otel_content_on_observations.json", [{
        "id": tid, "timestamp": t(700), "sessionId": "sess-31", "userId": "u-3110",
        "metadata": {"app.tenant": "harbor"}, "tags": ["roles:member"],
        "observations": [
            obs("oc-agent", "AGENT", "invoke_agent planwise", 700, 703, traceId=tid,
                input=json.dumps([{"role": "user", "parts": [{"type": "text", "content": q}]}]),
                output=json.dumps([{"role": "assistant", "parts": [{"type": "text", "content": "Done. Q1 is archived."}]}]),
                metadata={"attributes": {"gen_ai.operation.name": "invoke_agent"}}),
            obs("oc-gen", "GENERATION", "chat model-name", 700.1, 700.9, parent="oc-agent", traceId=tid,
                model="model-name-2026-10", promptName="help-assistant", promptVersion=42,
                metadata={"attributes": {"gen_ai.operation.name": "chat"}}),
            obs("oc-tool", "TOOL", "execute_tool move_board", 701, 701.3, parent="oc-agent", traceId=tid,
                input=json.dumps({"board": "q1", "folder": "Archive"}), output=json.dumps({"moved": True}),
                metadata={"attributes": {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "move_board",
                                         "gen_ai.tool.call.id": "call_m1"}}),
        ],
    }])


def api_pages():
    """Two pages of /api/public/v2/observations for one trace, with io as raw strings."""
    tid = "c2657018-e6ff-40aa-9353-70b34f516266"
    common = {"traceId": tid, "traceName": "assist", "tags": ["tenant:harbor", "roles:admin"], "release": "2026.11.3",
              "userId": "u-1001", "sessionId": "sess-12"}
    q = "Who last edited our Q3 launch board?"
    a = "Dana Okafor last edited it yesterday at 4:10 pm."
    page1 = [dict(obs("api-root", "SPAN", "assist", 600, 602, input=json.dumps(q), output=json.dumps(a)), **common),
             dict(obs("api-tool", "TOOL", "search_docs", 600.2, 600.5, parent="api-root",
                      input=json.dumps({"query": "Q3 launch board"}),
                      output=json.dumps({"doc_ids": ["ws/harbor/boards/q3-launch"]})), **common)]
    page2 = [dict(obs("api-gen", "GENERATION", "chat", 600.6, 601.9, parent="api-root", model="model-name",
                      input=json.dumps([{"role": "user", "content": q}]),
                      output=json.dumps({"role": "assistant", "content": a})), **common)]
    write("api/page1.json", {"data": page1, "meta": {"cursor": "cur-2"}})
    write("api/page2.json", {"data": page2, "meta": {"cursor": None}})


if __name__ == "__main__":
    nested_export()
    session()
    otel_via_langfuse()
    otel_content_on_observations()
    api_pages()

"""Builds the LangSmith test fixtures. Synthetic Planwise help-center data."""
import json, random, sys
from pathlib import Path

OUT = Path(sys.argv[1])

def uid(n):  # deterministic UUID-shaped ids
    return f"{n:08x}-0000-4000-8000-{n:012x}"

def ts(t):
    return f"2026-11-20T14:{t // 60:02d}:{t % 60:02d}.{(t * 37) % 1000000:06d}"

def dotted(chain):
    return ".".join(f"{ts(t).replace('-', '').replace(':', '').replace('.', '')}Z{i}" for t, i in chain)

def run(n, name, run_type, start, end, inputs, outputs, children=(), error=None, metadata=None, tags=None, extra=None):
    r = {"id": uid(n), "name": name, "run_type": run_type, "start_time": ts(start),
         "end_time": ts(end) if end is not None else None, "inputs": inputs, "outputs": outputs,
         "error": error, "extra": {"metadata": metadata or {}, **(extra or {})}, "tags": tags or [],
         "status": "error" if error else ("pending" if end is None else "success"),
         "session_id": "11111111-2222-4333-8444-555555555555"}
    r["child_runs"] = list(children)
    return r

def finalize(root):
    """Fill trace_id, parent_run_id and dotted_order the way LangSmith does."""
    def go(r, parent, chain):
        chain = chain + [(int_t(r["start_time"]), r["id"])]
        r["trace_id"] = root["id"]
        r["parent_run_id"] = parent
        r["dotted_order"] = dotted(chain)
        for c in r["child_runs"]:
            go(c, r["id"], chain)
    go(root, None, [])
    return root

def int_t(s):
    hh, mm, rest = s[11:].split(":")
    return int(mm) * 60 + int(rest.split(".")[0])

def flatten(root):
    out = []
    def go(r):
        out.append({k: v for k, v in r.items() if k != "child_runs"})
        for c in r["child_runs"]:
            go(c)
    go(root)
    return out

HARBOR_MD = {"app.tenant": "harbor", "app.user.roles": ["admin"],
             "app.user.permissions": ["boards:read:harbor", "docs:read:harbor"],
             "app.data.version": "planwise-snapshot-2026-11-20", "app.policy.version": "help-center-policy-v3",
             "app.prompt.version": "assistant-prompt-41", "user_id": "dana.okafor@harbor.example"}
LLM_MD = {"ls_provider": "provider", "ls_model_name": "model-name"}

def lc(cls, content, **kw):
    return {"lc": 1, "type": "constructor", "id": ["langchain", "schema", "messages", cls],
            "kwargs": {"content": content, **kw}}

# 1. One trace: a chain with a model call that asks for a tool, the tool, a retriever, and the final model call.
q1 = "Who last edited our Q3 launch board?"
a1 = "Dana Okafor last edited it yesterday at 4:10 pm. Questions? Write to dana.okafor@harbor.example."
single = finalize(run(1, "help_center_assistant", "chain", 0, 9,
    {"messages": [{"role": "user", "content": q1}]},
    {"messages": [{"role": "user", "content": q1},
                  {"role": "assistant", "content": "", "tool_calls": [{"id": "call_01", "type": "function",
                   "function": {"name": "get_board", "arguments": "{\"board\": \"q3-launch\"}"}}]},
                  {"role": "tool", "tool_call_id": "call_01", "content": "{\"last_editor\": \"Dana Okafor\"}"},
                  {"role": "assistant", "content": a1}]},
    metadata={**HARBOR_MD, "thread_id": None}, tags=["env:prod"],
    children=[
        run(2, "planwise_docs", "retriever", 1, 2, {"query": "Q3 launch board"},
            {"documents": [{"page_content": "Q3 launch board", "type": "Document",
                            "metadata": {"doc_id": "ws/harbor/boards/q3-launch"}},
                           {"page_content": "Editing boards", "type": "Document",
                            "metadata": {"doc_id": "help/edit-board"}}]}),
        run(3, "ChatModel", "llm", 2, 4, {"messages": [[lc("HumanMessage", q1)]]},
            {"generations": [[{"text": "", "message": lc("AIMessage", "", tool_calls=[
                {"name": "get_board", "args": {"board": "q3-launch"}, "id": "call_01"}])}]]},
            metadata=LLM_MD),
        run(4, "get_board", "tool", 4, 5, {"board": "q3-launch"},
            {"output": lc("ToolMessage", "{\"last_editor\": \"Dana Okafor\"}", tool_call_id="call_01")}),
        run(5, "ChatModel", "llm", 5, 9, {"messages": [[lc("HumanMessage", q1)]]},
            {"generations": [[{"text": a1, "message": lc("AIMessage", a1)}]]}, metadata=LLM_MD),
    ]))
(OUT / "nested.json").write_text(json.dumps(single, indent=2) + "\n")
flat = flatten(single)
random.Random(7).shuffle(flat)
for r in flat:
    r.pop("dotted_order")  # the flat file is ordered by start_time only
(OUT / "flat.jsonl").write_text("".join(json.dumps(r) + "\n" for r in flat))

# 2. A thread of three traces sharing thread_id conv-118, written out of order.
t1 = finalize(run(10, "help_center_assistant", "chain", 100, 104,
    {"question": "Which boards did we archive last week?"},
    {"answer": "You archived two boards: Q2 retro and Hiring pipeline."},
    metadata={"thread_id": "conv-118", **HARBOR_MD},
    children=[run(11, "search_docs", "tool", 101, 102, {"input": "{\"query\": \"archived boards\", \"tenant\": \"harbor\"}"},
                  {"output": {"doc_ids": ["ws/harbor/boards/q2-retro", "ws/harbor/boards/hiring"]}})]))
t2 = finalize(run(20, "help_center_assistant", "chain", 200, 205,
    {"question": "Can you restore the Q2 retro board?"},
    {"answer": "I couldn't restore it because the board wasn't found. An admin can restore it from Settings, then Archive."},
    metadata={"thread_id": "conv-118", **HARBOR_MD},
    children=[run(21, "restore_board", "tool", 201, 202, {"board": "q2-retro"}, None,
                  error="BoardNotFound: q2-retro")]))
t3 = finalize(run(30, "help_center_assistant", "chain", 300, 306,
    {"question": "How is Brightpath's launch board set up?"},
    {"answer": "Brightpath's launch board has four columns: Ideas, Building, Testing and Live."},
    metadata={"thread_id": "conv-118", **HARBOR_MD},
    children=[run(31, "planwise_docs", "retriever", 301, 302, {"query": "Brightpath launch board"},
                  {"documents": [{"page_content": "Launch board", "metadata": {"doc_id": "ws/brightpath/boards/launch"}},
                                 {"page_content": "A page with no id", "metadata": {}}]})]))
thread = flatten(t3) + flatten(t1) + flatten(t2)
(OUT / "thread.json").write_text(json.dumps({"runs": thread}, indent=2) + "\n")

# 3. Edge cases: an errored trace, a cut-off trace, hidden tool output, and an orphan run.
err = finalize(run(40, "help_center_assistant", "chain", 400, 401,
    {"question": "Export all boards to CSV"}, None, error="TimeoutError: upstream model",
    metadata={"app.tenant": "brightpath", "app.user.roles": "member"}))
cut = finalize(run(50, "help_center_assistant", "chain", 500, None,
    {"question": "Summarize this week's activity"}, None,
    metadata={"app.tenant": "brightpath"},
    children=[run(51, "ChatModel", "llm", 501, None, {"messages": [[lc("HumanMessage", "Summarize")]]}, None)]))
hidden = finalize(run(60, "help_center_assistant", "chain", 600, 603,
    {"question": "What's on my invoices?"},
    {"output": "You have two open invoices."},
    metadata={"session_id": "conv-200"}, tags=["tenant:brightpath", "roles=member"],
    children=[run(61, "get_invoices", "tool", 601, 602, {"account": "brightpath"}, {})]))
orphan = flatten(finalize(run(70, "lost_root", "chain", 700, 701, {"question": "x"}, {"output": "y"},
    children=[run(71, "search_docs", "tool", 700, 701, {"query": "x"}, {"output": []})])))[1:]
rows = flatten(err) + flatten(cut) + flatten(hidden) + orphan
(OUT / "edge.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

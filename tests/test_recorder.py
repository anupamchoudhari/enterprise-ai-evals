"""The recorder logs tool calls faithfully and never changes what the agent sees."""
import asyncio
import json

import pytest

from trace_capture import Recorder
from trace_capture.convert import hash_user_id
from trace_capture.recorder import RECORDER_FORMAT, line_to_trace, trace_to_line

IDENTITY = {"user_id": "u-118", "tenant": "harbor", "roles": ["admin"],
            "permissions": ["boards:read:harbor"]}
STATE = {"data": "planwise-snapshot-2026-11-20", "policy": "help-center-policy-v3"}


def read_lines(path):
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


@pytest.fixture
def rec(tmp_path):
    return Recorder(tmp_path / "recorded.jsonl", identity=IDENTITY, state_version=STATE, salt="test-salt")


def test_sync_call_is_logged_on_its_turn(rec):
    @rec.tool(side_effect="read", doc_ids=lambda r: r["doc_ids"])
    def search_docs(query, tenant="harbor", limit=5):
        return {"doc_ids": ["ws/harbor/boards/q3-launch"]}

    with rec.conversation("conv-118") as convo:
        convo.user("Who last edited our Q3 launch board?")
        search_docs("Q3 launch board")
        convo.reply("Dana last edited it yesterday.")

    [line] = read_lines(rec.path)
    assert line["recorder_format"] == RECORDER_FORMAT
    assert line["source"] == "recorder"
    assert line["conversation_id"] == "conv-118"
    assert line["status"] == "ok"
    assert line["identity"]["permissions"] == ["boards:read:harbor"]
    assert line["state_version"]["data"] == "planwise-snapshot-2026-11-20"
    [turn] = line["turns"]
    assert turn["reply"] == "Dana last edited it yesterday."
    assert turn["retrieved_doc_ids"] == ["ws/harbor/boards/q3-launch"]
    [call] = turn["tool_calls"]
    assert call["name"] == "search_docs"
    assert call["arguments"] == {"query": "Q3 launch board", "tenant": "harbor", "limit": 5}
    assert call["result"] == {"doc_ids": ["ws/harbor/boards/q3-launch"]}
    assert call["result_captured"] is True
    assert call["side_effect"] == "read"
    assert call["step"] == 1
    assert call["call_id"].startswith("rec-")
    assert call["started_at"].endswith("Z")
    assert call["duration_ms"] >= 0


def test_exception_is_logged_and_reraised_unchanged(rec):
    class Boom(RuntimeError):
        pass

    err = Boom("billing service down")

    @rec.tool(side_effect="read")
    def get_invoices(account):
        raise err

    with rec.conversation("conv-9") as convo:
        convo.user("Why was I charged twice?")
        with pytest.raises(Boom) as caught:
            get_invoices("acct-1")
        assert caught.value is err
        convo.reply("I couldn't reach billing.")

    [call] = read_lines(rec.path)[0]["turns"][0]["tool_calls"]
    assert call["error"] == "Boom: billing service down"
    assert call["result_captured"] is False
    assert call["result"] is None


def test_async_tools_log_the_same_fields(rec):
    @rec.tool(side_effect="read")
    def sync_tool(q):
        return {"q": q}

    @rec.tool(side_effect="read")
    async def async_tool(q):
        await asyncio.sleep(0)
        return {"q": q}

    async def main():
        async with rec.conversation("conv-a") as convo:
            convo.user("hi")
            sync_tool("x")
            assert await async_tool("x") == {"q": "x"}
            convo.reply("ok")

    asyncio.run(main())
    a, b = read_lines(rec.path)[0]["turns"][0]["tool_calls"]
    assert set(a) == set(b)
    for key in ("arguments", "result", "result_captured", "side_effect", "error"):
        assert a[key] == b[key], key
    assert (a["step"], b["step"]) == (1, 2)


def test_async_exception_is_reraised(rec):
    @rec.tool
    async def broken():
        raise ValueError("nope")

    async def main():
        with rec.conversation("c") as convo:
            convo.user("hi")
            with pytest.raises(ValueError):
                await broken()
            convo.reply("sorry")

    asyncio.run(main())
    [call] = read_lines(rec.path)[0]["turns"][0]["tool_calls"]
    assert call["error"] == "ValueError: nope"
    assert call["side_effect"] == "unknown"


def test_redaction_runs_before_the_line_is_written(rec):
    @rec.tool(side_effect="read")
    def lookup_owner(board):
        return {"owner": "dana.okafor@harbor.example", "phone": "+1 555-010-0199"}

    with rec.conversation("c") as convo:
        convo.user("Email the summary to ops@harbor.example")
        lookup_owner("q3")
        convo.reply("Sent to ops@harbor.example")

    raw = rec.path.read_text()
    assert "@harbor.example" not in raw
    assert "555-010-0199" not in raw
    turn = read_lines(rec.path)[0]["turns"][0]
    assert turn["user"] == "Email the summary to [email]"
    call = turn["tool_calls"][0]
    assert call["result"] == {"owner": "[email]", "phone": "[phone]"}
    assert call["result_redacted"] is True
    assert call["result_captured"] is True


def test_redaction_can_be_turned_off(tmp_path):
    rec = Recorder(tmp_path / "r.jsonl", redact=None, salt="s")
    with rec.conversation("c") as convo:
        convo.user("mail ops@harbor.example")
        convo.reply("ok")
    assert "ops@harbor.example" in rec.path.read_text()


def test_result_that_is_not_json_is_stored_as_repr(rec):
    class Board:
        def __repr__(self):
            return "Board(q3-launch)"

    @rec.tool(side_effect="read")
    def get_board(board_id):
        return Board()

    with rec.conversation("c") as convo:
        convo.user("show the board")
        get_board("q3")
        convo.reply("here")

    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["result"] == "Board(q3-launch)"
    assert call["result_serialized"] == "repr"
    assert call["result_captured"] is True


def test_large_result_is_cut_and_marked(tmp_path):
    rec = Recorder(tmp_path / "r.jsonl", max_result_bytes=100, salt="s")

    @rec.tool(side_effect="read")
    def export_board():
        return {"rows": ["row"] * 200}

    with rec.conversation("c") as convo:
        convo.user("export")
        assert len(export_board()["rows"]) == 200  # the agent still gets the whole result
        convo.reply("done")

    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["result_truncated"] is True
    assert call["result_captured"] is True
    assert len(call["result"].encode()) <= 100


def test_tool_outside_a_conversation_runs_and_is_not_logged(rec):
    @rec.tool(side_effect="read")
    def ping():
        return "pong"

    assert ping() == "pong"
    assert not rec.path.exists()


def test_conversation_that_raises_is_written_as_an_error(rec):
    with pytest.raises(TimeoutError):
        with rec.conversation("c") as convo:
            convo.user("hi")
            raise TimeoutError("model timed out")
    [line] = read_lines(rec.path)
    assert line["status"] == "error"
    assert line["turns"][0]["reply"] is None


def test_per_conversation_identity_wins_field_by_field(rec):
    with rec.conversation("c", identity={"user_id": "u-7", "tenant": "brightpath"},
                          state_version={"model": "provider/model-b"}) as convo:
        convo.user("hi")
        convo.set_identity(roles=["member"])
        convo.reply("hello")
    line = read_lines(rec.path)[0]
    assert line["identity"]["tenant"] == "brightpath"
    assert line["identity"]["user_ref"] == hash_user_id("u-7", "test-salt")
    assert line["identity"]["roles"] == ["member"]
    assert line["identity"]["permissions"] == ["boards:read:harbor"]  # from the recorder
    assert line["state_version"]["data"] == "planwise-snapshot-2026-11-20"
    assert line["state_version"]["model"] == "provider/model-b"


def test_methods_leave_out_self(rec):
    class Tools:
        @rec.tool(side_effect="write", name="create_board")
        def create(self, title):
            return {"id": "b-1"}

    with rec.conversation("c") as convo:
        convo.user("make a board")
        Tools().create("Launch")
        convo.reply("made it")
    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["name"] == "create_board"
    assert call["arguments"] == {"title": "Launch"}
    assert call["side_effect"] == "write"


def test_bad_side_effect_and_bad_fields_are_rejected(tmp_path):
    rec = Recorder(tmp_path / "r.jsonl", salt="s")
    with pytest.raises(ValueError):
        rec.tool(side_effect="delete")
    with pytest.raises(ValueError):
        Recorder(tmp_path / "r.jsonl", identity={"tennant": "harbor"}, salt="s")


def test_a_bad_doc_ids_extractor_does_not_break_the_agent(rec):
    @rec.tool(side_effect="read", doc_ids=lambda r: r["missing_key"])
    def search(q):
        return {"doc_ids": []}

    with rec.conversation("c") as convo:
        convo.user("q")
        assert search("q") == {"doc_ids": []}
        convo.reply("a")
    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["result_captured"] is True


def test_line_round_trips_through_captured_trace(rec):
    @rec.tool(side_effect="read")
    def search(q):
        return {"doc_ids": ["a"]}

    with rec.conversation("c") as convo:
        convo.user("q")
        search("q")
        convo.reply("a")
    line = read_lines(rec.path)[0]
    trace = line_to_trace(line)
    assert trace_to_line(trace) == line


def test_unknown_format_is_rejected():
    with pytest.raises(ValueError, match="recorder_format"):
        line_to_trace({"source": "recorder", "trace_id": "x"})


def test_user_ids_are_hashed_before_they_are_written(rec):
    with rec.conversation("c", identity={"user_id": "dana.okafor@harbor.example"}) as convo:
        convo.user("hi")
        convo.reply("hello")
    raw = rec.path.read_text()
    assert "dana.okafor" not in raw
    ident = read_lines(rec.path)[0]["identity"]
    assert ident["user_id"] is None
    assert ident["user_ref"] == hash_user_id("dana.okafor@harbor.example", "test-salt")


def test_keep_user_id_writes_the_raw_id_next_to_its_hash(tmp_path):
    rec = Recorder(tmp_path / "r.jsonl", identity={"user_id": "u-118"}, keep_user_id=True, salt="s")
    with rec.conversation("c") as convo:
        convo.user("hi")
        convo.reply("hello")
    ident = read_lines(rec.path)[0]["identity"]
    assert ident["user_id"] == "u-118"
    assert ident["user_ref"] == hash_user_id("u-118", "s")


def test_salt_comes_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("EVALS_USER_ID_SALT", "env-salt")
    rec = Recorder(tmp_path / "a.jsonl", identity={"user_id": "u-1"})
    with rec.conversation("c") as convo:
        convo.user("hi")
        convo.reply("hello")
    assert read_lines(rec.path)[0]["identity"]["user_ref"] == hash_user_id("u-1", "env-salt")


@pytest.mark.parametrize("env", [None, ""])
def test_recorder_refuses_to_start_without_a_salt(tmp_path, monkeypatch, env):
    if env is None:
        monkeypatch.delenv("EVALS_USER_ID_SALT", raising=False)
    else:
        monkeypatch.setenv("EVALS_USER_ID_SALT", env)
    with pytest.raises(ValueError, match="EVALS_USER_ID_SALT"):
        Recorder(tmp_path / "b.jsonl", identity={"user_id": "u-1"})
    assert not (tmp_path / "b.jsonl").exists()


def test_cancelled_call_is_logged_as_a_missing_result(rec):
    @rec.tool(side_effect="read")
    async def slow_search(q):
        await asyncio.sleep(10)

    async def main():
        async with rec.conversation("c") as convo:
            convo.user("q")
            task = asyncio.ensure_future(slow_search("q"))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            convo.reply("timed out")

    asyncio.run(main())
    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["arguments"] == {"q": "q"}
    assert call["result_captured"] is False
    assert call["error"] is None


def test_keyboard_interrupt_is_not_logged_as_a_tool_error(rec):
    @rec.tool(side_effect="read")
    def search(q):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        with rec.conversation("c") as convo:
            convo.user("q")
            search("q")
    call = read_lines(rec.path)[0]["turns"][0]["tool_calls"][0]
    assert call["result_captured"] is False
    assert call["error"] is None

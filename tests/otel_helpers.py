"""Build OTLP JSON for tests. Used by tests/fixtures/otel/make_fixtures.py and by inline tests.

Everything here is synthetic, from the Planwise help-center world. Safe to publish.
"""
import datetime as dt
import json

BASE = dt.datetime(2026, 11, 20, 14, 2, 11, tzinfo=dt.timezone.utc)


def ns(seconds: float) -> str:
    """Nanoseconds since the epoch, as OTLP JSON writes them, `seconds` after BASE."""
    return str(int((BASE.timestamp() + seconds) * 1e9))


def value(v):
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [value(x) for x in v]}}
    if isinstance(v, dict):
        return {"kvlistValue": {"values": attrs(v)}}
    return {"stringValue": str(v)}


def attrs(d: dict) -> list:
    return [{"key": k, "value": value(v)} for k, v in d.items()]


def span(trace_id, span_id, name, start, end, parent=None, error=None, events=None, **attributes):
    s = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": 3 if name.startswith(("chat", "execute_tool")) else 1,
        "startTimeUnixNano": ns(start),
        "attributes": attrs(attributes),
    }
    if end is not None:
        s["endTimeUnixNano"] = ns(end)
    if parent:
        s["parentSpanId"] = parent
    if error:
        s["status"] = {"code": 2, "message": error}
    if events:
        s["events"] = [{"name": n, "timeUnixNano": ns(t), "attributes": attrs(a)} for n, t, a in events]
    return s


def request(spans, resource=None):
    return {"resourceSpans": [{
        "resource": {"attributes": attrs(resource or {"service.name": "planwise-assistant"})},
        "scopeSpans": [{"scope": {"name": "planwise.genai"}, "spans": spans}],
    }]}


def msgs(*items):
    """JSON for gen_ai.input.messages or gen_ai.output.messages. Items are (role, parts...) tuples."""
    out = []
    for role, *parts in items:
        ps = []
        for p in parts:
            ps.append({"type": "text", "content": p} if isinstance(p, str) else p)
        out.append({"role": role, "parts": ps})
    return json.dumps(out)


def tool_call(call_id, name, arguments):
    return {"type": "tool_call", "id": call_id, "name": name, "arguments": arguments}


def tool_response(call_id, result):
    return {"type": "tool_call_response", "id": call_id, "result": result}


def dump(path, *requests, lines=False):
    with open(path, "w", encoding="utf-8") as f:
        if lines:
            for r in requests:
                f.write(json.dumps(r) + "\n")
        else:
            json.dump(requests[0], f, indent=1)
            f.write("\n")

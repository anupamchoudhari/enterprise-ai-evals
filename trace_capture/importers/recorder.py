"""Read the files that `trace_capture.Recorder` writes.

The recorder already writes `CapturedTrace` fields, so this importer only reads
the lines back. Everything else (joining lines of one conversation, hashing user
ids, redaction, labelling) runs in the shared `TraceImporter.run`, the same as
for the OpenTelemetry, Langfuse and LangSmith importers.

`source` can be one JSONL file or a folder, in which case every `*.jsonl` file
in it is read in name order.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Union

from ..base import TraceImporter
from ..model import CapturedTrace
from ..recorder import line_to_trace


class RecorderImporter(TraceImporter):
    name = "recorder"

    def read(self, source: Union[str, Path]) -> Iterable[dict]:
        path = Path(source)
        files = sorted(p for p in path.rglob("*.jsonl") if p.is_file()) if path.is_dir() else [path]
        for file in files:
            with open(file, encoding="utf-8") as f:
                for n, line in enumerate(f, start=1):
                    if not line.strip():
                        continue
                    try:
                        raw = json.loads(line)
                    except json.JSONDecodeError as e:
                        raise ValueError(f"{file}, line {n}: not valid JSON ({e.msg})") from None
                    if not isinstance(raw, dict):
                        raise ValueError(f"{file}, line {n}: expected a JSON object")
                    raw["_where"] = f"{file}, line {n}"
                    yield raw

    def parse(self, raw: dict) -> list[CapturedTrace]:
        raw = dict(raw)
        where = raw.pop("_where", "recorder line")
        try:
            return [line_to_trace(raw)]
        except (ValueError, TypeError) as e:
            raise ValueError(f"{where}: {e}") from None

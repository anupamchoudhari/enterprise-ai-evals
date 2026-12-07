"""Turn real agent traces into draft golden cases and outputs.

Importers for OpenTelemetry GenAI, Langfuse and LangSmith, a tool-call recorder,
a labeler for re-grade, replay and rerun, code-check triage, an optional
behavior judge, and the `evals` command. See toolkit/trace-capture.md.
"""
__version__ = "0.1.0"

from .model import (  # noqa: E402
    CapturedTrace,
    Identity,
    StateVersion,
    Supports,
    ToolCall,
    Turn,
    UseSupport,
)
from .base import ImportOptions, ImportResult, TraceImporter  # noqa: E402
from .recorder import Recorder  # noqa: E402

__all__ = [
    "__version__",
    "CapturedTrace",
    "Identity",
    "ImportOptions",
    "ImportResult",
    "Recorder",
    "StateVersion",
    "Supports",
    "ToolCall",
    "TraceImporter",
    "Turn",
    "UseSupport",
]

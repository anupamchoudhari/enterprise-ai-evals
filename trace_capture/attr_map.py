"""One attribute map for every importer.

Tracing tools have no standard place for tenant, roles, permissions or data
version. The attribute map names where a team keeps them: span attributes for
OpenTelemetry, run metadata or tags for LangSmith, trace metadata for Langfuse.
One YAML file works for every importer, so a team that sends traces to two
tools writes it once.

Each field takes one name or a list of names, tried in order. Keys left out of
the file keep their defaults, and unknown keys are an error, so a typo can't
quietly drop a tenant.

```yaml
tenant: [app.tenant, org_id]
roles: app.user.roles
data: app.data.version
read_tools: [search_docs, get_invoices]
write_tools: [move_board]
retrieval_tools: [search_docs]
```
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Iterable, Optional, Union

KEY_FIELDS = ("user_id", "tenant", "roles", "permissions", "data", "policy", "prompt", "fixture")
TOOL_FIELDS = ("retrieval_tools", "read_tools", "write_tools")


def _names(value: Union[str, Iterable[str], None]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(v) for v in value)


@dataclass
class AttrMap:
    """Where identity and versions live in a trace, and what each tool does.

    Attributes:
        user_id: keys that may hold the user id. The converter hashes it.
        tenant: the user's tenant or workspace.
        roles: who the user is. The value may be a list, a JSON list or a comma-separated string.
        permissions: what the tools let the user touch. Same value forms as roles.
        data, policy, prompt: the data snapshot, policy and prompt versions.
        fixture: an id or path that restores the data version in a sandbox.
        retrieval_tools: tools whose results list retrieved documents.
        read_tools: tools that only read. They get `side_effect: read`.
        write_tools: tools that change something. They get `side_effect: write`.
            Any other tool gets `unknown`, because a replay can't tell whether
            repeating it is safe.
    """

    user_id: tuple[str, ...] = ("user.id", "enduser.id", "user_id")
    tenant: tuple[str, ...] = ("app.tenant", "tenant")
    roles: tuple[str, ...] = ("app.user.roles", "user_roles", "roles")
    permissions: tuple[str, ...] = ("app.user.permissions", "permissions")
    data: tuple[str, ...] = ("app.data.version", "data_version")
    policy: tuple[str, ...] = ("app.policy.version", "policy_version")
    prompt: tuple[str, ...] = ("app.prompt.version", "prompt_version")
    fixture: tuple[str, ...] = ("app.data.fixture", "data_fixture")
    retrieval_tools: tuple[str, ...] = ()
    read_tools: tuple[str, ...] = ()
    write_tools: tuple[str, ...] = ()

    def __post_init__(self):
        for f in fields(self):
            setattr(self, f.name, _names(getattr(self, f.name)))

    def side_effect(self, tool: str) -> str:
        if tool in self.write_tools:
            return "write"
        if tool in self.read_tools:
            return "read"
        return "unknown"

    @classmethod
    def from_dict(cls, data: Optional[dict], where: str = "attribute map") -> "AttrMap":
        """Build a map from overrides. Keys left out keep their defaults; unknown keys are an error."""
        data = data or {}
        if not isinstance(data, dict):
            raise ValueError(f"{where}: expected a mapping of field to key names")
        known = KEY_FIELDS + TOOL_FIELDS
        unknown = sorted(set(data) - set(known))
        if unknown:
            raise ValueError(f"{where}: unknown keys {unknown}. Known keys: {sorted(known)}")
        return cls(**data)


def load_attr_map(path: Union[str, Path]) -> AttrMap:
    """Read an attribute map from a YAML file."""
    import yaml

    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    return AttrMap.from_dict(data, str(path))

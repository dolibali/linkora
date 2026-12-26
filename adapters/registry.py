"""Explicit targets, lazy imports and stable on-disk identities."""
from contextvars import ContextVar
from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .base import Adapter


class Target:
    """Only fields that affect the public schema are needed for tools/list."""
    def __init__(self, entry, *, can_wake=False, requires_cwd=False):
        self.entry = entry
        self.can_wake = can_wake
        self.requires_cwd = requires_cwd


TARGETS = {
    "claude_manager": Target("adapters.claude.sandboxes.manager:ClaudeManager", can_wake=True),
    "claude_desktop": Target("adapters.claude.desktop:ClaudeDesktop", can_wake=True),
    "codex": Target("adapters.codex.desktop:Codex", requires_cwd=True),
}


class Registry(dict):
    def __getitem__(self, name: str) -> "type[Adapter]":
        value = super().__getitem__(name)
        if isinstance(value, Target):
            module, symbol = value.entry.split(":")
            value = getattr(import_module(module), symbol)
            self[name] = value
        return value


ADAPTERS = Registry(TARGETS)
# Old shell and ledger identifiers are always Manager, even on a Mac with both apps.
ALIASES = {"claude": "claude_manager"}
manager_account = ContextVar("manager_account", default=None)


def worker_env():
    binding = manager_account.get()
    return {"LINKORA_MANAGER_ACCOUNT": binding[0]} if binding else {}


def ledger(agent):
    return "claude" if agent == "claude_manager" else agent


def from_ledger(value):
    return ALIASES.get(value, value)


def resolve_caller(meta, caller):
    codex = "threadId" in meta
    claude = "claudecode/sessionId" in meta or "claudecode/toolUseId" in meta
    if codex == claude:
        raise ValueError("notify_requires_unique_caller")
    # Existing Manager registrations use 'serve codex'. Native MCP explicitly
    # binds its own source at startup. Never infer it from the selected window.
    source = caller or ("codex" if codex else "claude_manager")
    if source not in ADAPTERS or not any(k in meta for k in ADAPTERS[source].origin_keys):
        raise ValueError("notify_requires_unique_caller")
    return source


def destinations(values):
    names = tuple(dict.fromkeys(ALIASES.get(name, name) for name in values))
    if not names or any(name not in ADAPTERS for name in names):
        raise ValueError("unsupported_target")
    return names


def tagged(agent, data):
    binding = manager_account.get() if agent == "claude_manager" else None
    return {**data, "target": agent, **({"account": binding[1]} if binding else {})}

"""Supported tools. To add one, implement ``Provider`` in a new module and register it here."""

from collections.abc import Callable

from relay.providers.base import ImportOptions, Provider, SessionInfo
from relay.providers.claude_code import ClaudeCodeProvider

PROVIDERS: dict[str, Callable[[], Provider]] = {
    ClaudeCodeProvider.name: ClaudeCodeProvider,
}

__all__ = ["PROVIDERS", "ImportOptions", "Provider", "SessionInfo"]

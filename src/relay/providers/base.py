"""The contract every tool-specific provider implements."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from relay.paths import PathMapper


@dataclass(frozen=True)
class SessionInfo:
    id: str
    title: str
    cwd: str
    updated_at: datetime
    archived: bool


@dataclass(frozen=True)
class ImportOptions:
    dry_run: bool = False
    force: bool = False
    # Provider-specific namespace on the target machine (Claude desktop: "<account>/<org>").
    scope: str | None = None


class Provider(Protocol):
    """Moves one tool's sessions in and out of a bundle.

    ``export`` copies sessions unchanged (minus anything that must not leave the
    machine) into ``staging``; ``import_`` reads them back from an unpacked bundle,
    rewrites paths with ``mapper`` and writes them into the tool's own storage.
    """

    name: str

    def list_sessions(self) -> list[SessionInfo]: ...

    def export(self, session_ids: Sequence[str], staging: Path) -> list[str]:
        """Stage the given sessions; returns the ids actually exported."""
        ...

    def import_(self, staging: Path, mapper: PathMapper, options: ImportOptions) -> Iterator[str]:
        """Import every staged session, yielding human-readable progress lines.

        Raises ``RelayError`` at the end if any session could not be imported.
        """
        ...

"""relay: move AI coding-assistant sessions between machines."""

import json
from pathlib import Path


class RelayError(Exception):
    """An expected, user-facing failure. The CLI prints it as one line, without a traceback."""


def read_json(path: Path) -> object:
    """Parse a JSON file, turning I/O and syntax problems into a ``RelayError``."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RelayError(f"cannot read {path.name}: {exc}") from None

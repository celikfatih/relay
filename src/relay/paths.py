"""Rewrite absolute path prefixes inside text, JSON and file contents."""

import json
import posixpath
import re
from collections.abc import Iterable

from relay import RelayError

# A prefix only matches as a whole path: never glued to a longer component on either side.
# "/Users/a" must not match inside "/Users/ab", "/Users/a.bak" or "/mnt/Users/a",
# but must match "/Users/a/x", "file:///Users/a" and the "/Users/a" in "cd /Users/a.".
# A preceding escaped newline/tab (JSON text nested inside a JSON string) also counts as a start.
_BEFORE = r"(?:(?<![\w.-])|(?<=\\[nrt]))"
_AFTER = r"(?![\w-]|\.[\w.-])"

type Mapping = tuple[str, str]


def parse_mapping(spec: str) -> Mapping:
    """Parse a CLI ``OLD=NEW`` mapping."""
    old, separator, new = spec.partition("=")
    if not separator:
        raise RelayError(f"invalid mapping {spec!r}: expected OLD=NEW")
    return old, new


def _normalize(path: str) -> str:
    if not path.startswith("/") or "\0" in path:
        raise RelayError(f"mapping paths must be absolute: {path!r}")
    normalized = posixpath.normpath(path)
    if normalized == "/":
        raise RelayError("mapping the filesystem root is not allowed")
    return normalized


class PathMapper:
    """An immutable set of ``old prefix -> new prefix`` rewrites applied in a single pass.

    The longest matching prefix wins, and text produced by one rewrite is never
    rewritten again, so overlapping or chained mappings behave predictably.
    When the same old prefix is given twice, the first one wins.
    """

    def __init__(self, mappings: Iterable[Mapping] = ()) -> None:
        merged: dict[str, str] = {}
        for old, new in mappings:
            merged.setdefault(_normalize(old), _normalize(new))
        self._mappings = dict(sorted(merged.items(), key=lambda item: len(item[0]), reverse=True))
        alternatives = "|".join(re.escape(old) for old in self._mappings)
        self._pattern = re.compile(f"{_BEFORE}(?:{alternatives}){_AFTER}") if merged else None

    @property
    def mappings(self) -> dict[str, str]:
        return dict(self._mappings)

    def with_mapping(self, old: str, new: str) -> "PathMapper":
        """A new mapper with one more rewrite that takes precedence for the same ``old``."""
        return PathMapper([(old, new), *self._mappings.items()])

    def map_text(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda match: self._mappings[match.group(0)], text)

    def map_json(self, value: object) -> object:
        """A copy of a parsed JSON value with every string (object keys too) rewritten."""
        match value:
            case str():
                return self.map_text(value)
            case list():
                return [self.map_json(item) for item in value]
            case dict():
                return {self.map_text(key): self.map_json(item) for key, item in value.items()}
            case _:
                return value

    def rewrite_bytes(self, data: bytes, suffix: str) -> bytes:
        """Rewrite file contents, choosing the strategy from the file suffix.

        JSON is rewritten structurally so a new path containing quotes or backslashes
        can never break the document. Lines or files that are not valid JSON are kept
        unchanged, and anything that is not UTF-8 text is treated as binary and kept as is.
        """
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data
        if suffix == ".jsonl":
            # Split on "\n" only: str.splitlines() would also break on U+2028 and friends,
            # which JSON.stringify leaves raw inside strings.
            text = "\n".join(self._rewrite_json_line(line) for line in text.split("\n"))
        elif suffix == ".json":
            text = self._rewrite_json(text)
        else:
            text = self.map_text(text)
        # Lone surrogates (legal in JSON strings, not in UTF-8) can only come from parsed
        # JSON strings, so writing them back as \uXXXX escapes keeps the JSON identical.
        return text.encode("utf-8", "backslashreplace")

    def _rewrite_json_line(self, line: str) -> str:
        body = line.removesuffix("\r")
        return self._rewrite_json(body) + line[len(body) :]

    def _rewrite_json(self, text: str) -> str:
        try:
            value = json.loads(text)
            mapped = self.map_json(value)
        except (ValueError, RecursionError):
            return text
        if mapped == value:
            return text  # untouched JSON stays byte-for-byte identical
        return json.dumps(mapped, ensure_ascii=False, separators=(",", ":"))

"""Claude Code sessions: CLI transcripts under ``~/.claude`` plus the desktop app's
sidebar records under ``~/Library/Application Support/Claude`` (macOS).

Bundle layout, one folder per session::

    claude-code/<cli-session-id>/
        session.json      allowlisted sidebar record + source facts needed for import
        transcript.jsonl  ~/.claude/projects/<project>/<id>.jsonl
        session/          ~/.claude/projects/<project>/<id>/  (subagents, tool results, title)
        memory/           ~/.claude/projects/<project>/memory/
        plans/            ~/.claude/plans/<slug>.md
        file-history/     ~/.claude/file-history/<id>/        (kept byte-for-byte)
        side-notes/       <desktop>/side-session-notes/local_<id>/
"""

import json
import logging
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple, Self

from relay import RelayError, read_json
from relay.paths import PathMapper
from relay.providers.base import ImportOptions, SessionInfo

log = logging.getLogger(__name__)

SESSIONS_DIR = "claude-code-sessions"
# Claude Code appends a hash to project folder names longer than this; we can't reproduce it.
MAX_PROJECT_DIR_LEN = 200

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
UUID_RE = re.compile(_UUID)
LOCAL_ID_RE = re.compile(f"local_{_UUID}")
SCOPE_RE = re.compile(f"{_UUID}/{_UUID}")
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
PROJECT_DIR_RE = re.compile(r"[A-Za-z0-9-]{1,255}")

# Sidebar fields worth carrying over, with the JSON type each must have. Everything else
# (MCP servers, tool toggles, connector holders, environment ids, prompt/tool snapshots,
# permission mode) is machine- or install-specific and never leaves the source machine.
# A carried-over permission mode such as "bypassPermissions" would silently re-arm on the
# new machine, so it is dropped.
DESKTOP_FIELDS: dict[str, type | tuple[type, ...]] = {
    "sessionId": str,
    "cliSessionId": str,
    "cwd": str,
    "originCwd": str,
    "gitAnchorsFolderRealpath": str,
    "folderPlace": dict,  # {"cwd": str, "realPath": str}
    "title": str,
    "titleSource": str,
    "model": str,
    "effort": str,
    "isArchived": bool,
    "createdAt": (int, float),
    "lastActivityAt": (int, float),
    "lastFocusedAt": (int, float),
    "lastTurnEdgeAt": (int, float),
}

EPOCH = datetime.fromtimestamp(0, UTC)

type Transform = Callable[[Path], bytes]


class _PendingWrite(NamedTuple):
    dest: Path
    data: bytes
    root: Path  # dest must stay inside this folder


def encode_project_dir(cwd: str) -> str:
    """Claude Code's project folder name for a working directory.

    Claude Code (JavaScript) replaces every non-alphanumeric UTF-16 code unit with "-",
    so characters outside the BMP (emoji) become two dashes.
    """
    return re.sub(r"[^a-zA-Z0-9]", "-", re.sub(r"[\U00010000-\U0010ffff]", "--", cwd))


def default_claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()


def default_desktop_home() -> Path:
    if sys.platform != "darwin":
        raise RelayError("the Claude desktop app layout is only supported on macOS for now")
    return Path.home() / "Library" / "Application Support" / "Claude"


@dataclass(frozen=True)
class _Record:
    """A desktop sidebar record that points at a CLI transcript."""

    path: Path
    scope: str
    data: dict[str, Any]

    @property
    def cli_id(self) -> str:
        return self.data["cliSessionId"]

    @property
    def local_id(self) -> str:
        return self.path.stem

    def info(self) -> SessionInfo:
        return SessionInfo(
            id=self.cli_id,
            title=str(self.data.get("title") or "(untitled)"),
            cwd=str(self.data.get("cwd") or ""),
            updated_at=_from_millis(self.data.get("lastActivityAt")),
            archived=bool(self.data.get("isArchived")),
        )


@dataclass(frozen=True)
class _Meta:
    """A validated ``session.json`` from a bundle. Bundles are untrusted input."""

    cli_id: str
    local_id: str
    scope: str
    source_cwd: str
    source_claude_home: str
    source_project_dir: str
    desktop: dict[str, Any]

    @classmethod
    def load(cls, session_dir: Path) -> Self:
        raw = read_json(session_dir / "session.json")
        if not isinstance(raw, dict) or not isinstance(raw.get("desktop"), dict):
            raise RelayError("malformed session.json")
        # Re-applied on import so a hand-edited bundle cannot smuggle settings in.
        desktop = _allowlisted(raw["desktop"])
        cli_id = _valid(UUID_RE, session_dir.name, "session id")
        if desktop.get("cliSessionId") != cli_id:
            raise RelayError("session.json belongs to a different session")
        _absolute(desktop.get("cwd"), "desktop cwd")
        return cls(
            cli_id=cli_id,
            local_id=_valid(LOCAL_ID_RE, desktop.get("sessionId"), "desktop session id"),
            scope=_valid(SCOPE_RE, raw.get("scope"), "scope"),
            source_cwd=_absolute(raw.get("source_cwd"), "source_cwd"),
            source_claude_home=_absolute(raw.get("source_claude_home"), "source_claude_home"),
            source_project_dir=_valid(
                PROJECT_DIR_RE, raw.get("source_project_dir"), "source_project_dir"
            ),
            desktop=desktop,
        )


class ClaudeCodeProvider:
    name = "claude-code"

    def __init__(self, claude_home: Path | None = None, desktop_home: Path | None = None) -> None:
        self.claude_home = claude_home or default_claude_home()
        self.desktop_home = desktop_home or default_desktop_home()

    # --- export side (source machine) ---------------------------------------------------

    def list_sessions(self) -> list[SessionInfo]:
        infos = (record.info() for record in self._records())
        return sorted(infos, key=lambda info: info.updated_at, reverse=True)

    def export(self, session_ids: Sequence[str], staging: Path) -> list[str]:
        known: dict[str, _Record] = {}
        for record in self._records():
            known[record.cli_id] = known[record.local_id] = record
        unknown = [sid for sid in session_ids if sid not in known]
        if unknown:
            raise RelayError(f"unknown session(s): {', '.join(unknown)}; run `relay list`")
        selected = {known[sid].cli_id: known[sid] for sid in session_ids}
        for cli_id, record in selected.items():
            self._export_one(record, staging / self.name / cli_id)
        return list(selected)

    def _records(self) -> Iterator[_Record]:
        for path in sorted((self.desktop_home / SESSIONS_DIR).glob("*/*/local_*.json")):
            scope = f"{path.parent.parent.name}/{path.parent.name}"
            if path.is_symlink() or not (
                SCOPE_RE.fullmatch(scope) and LOCAL_ID_RE.fullmatch(path.stem)
            ):
                continue
            try:
                data = read_json(path)
            except RelayError as exc:
                log.warning("skipping desktop record %s: %s", path.name, exc)
                continue
            # Records without a CLI session were never started; there is nothing to move.
            if isinstance(data, dict) and UUID_RE.fullmatch(str(data.get("cliSessionId") or "")):
                yield _Record(path, scope, data)

    def _export_one(self, record: _Record, dest: Path) -> None:
        transcript = self._transcript(record.cli_id)
        project_dir = transcript.parent
        slugs, cwds = _scan(transcript)
        candidates = [record.data.get("cwd"), record.data.get("originCwd"), *cwds]
        meta = {
            "desktop": _allowlisted(record.data),
            "scope": record.scope,
            "source_cwd": _source_cwd(candidates, project_dir.name),
            "source_claude_home": str(self.claude_home),
            "source_project_dir": project_dir.name,
        }
        dest.mkdir(parents=True)
        (dest / "session.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        _copy_file(transcript, dest / "transcript.jsonl")
        _copy_tree(project_dir / record.cli_id, dest / "session")
        _copy_tree(project_dir / "memory", dest / "memory")
        _copy_tree(self.claude_home / "file-history" / record.cli_id, dest / "file-history")
        _copy_tree(self.desktop_home / "side-session-notes" / record.local_id, dest / "side-notes")
        for slug in slugs:
            _copy_file(self.claude_home / "plans" / f"{slug}.md", dest / "plans" / f"{slug}.md")

    def _transcript(self, cli_id: str) -> Path:
        projects = self.claude_home / "projects"
        found = [
            path
            for path in projects.glob(f"*/{cli_id}.jsonl")
            if path.is_file() and not path.is_symlink()
        ]
        if not found:
            raise RelayError(f"{cli_id}: transcript not found under {projects}")
        return max(found, key=lambda path: path.stat().st_mtime)

    # --- import side (target machine) ---------------------------------------------------

    def import_(self, staging: Path, mapper: PathMapper, options: ImportOptions) -> Iterator[str]:
        session_dirs = sorted(path for path in (staging / self.name).glob("*") if path.is_dir())
        if not session_dirs:
            raise RelayError("the bundle contains no Claude Code sessions")
        failed = 0
        for session_dir in session_dirs:
            try:
                yield from self._import_one(session_dir, mapper, options)
            except (RelayError, OSError, ValueError) as exc:
                failed += 1
                yield f"error  {session_dir.name}: {exc}"
        if failed:
            raise RelayError(f"{failed} of {len(session_dirs)} session(s) could not be imported")

    def _import_one(
        self, session_dir: Path, mapper: PathMapper, options: ImportOptions
    ) -> Iterator[str]:
        # Everything is validated and rewritten before the first write, so a bad session
        # leaves nothing behind.
        meta = _Meta.load(session_dir)
        target_cwd = mapper.map_text(meta.source_cwd)
        project_name = encode_project_dir(target_cwd)
        if len(project_name) > MAX_PROJECT_DIR_LEN:
            raise RelayError(f"{target_cwd} is too long for Claude Code's project folder naming")
        project_dir = self.claude_home / "projects" / project_name
        mapper = mapper.with_mapping(meta.source_claude_home, str(self.claude_home)).with_mapping(
            f"{meta.source_claude_home}/projects/{meta.source_project_dir}", str(project_dir)
        )
        record = mapper.map_json(meta.desktop)
        scope = self._target_scope(meta.scope, options.scope)
        writes = self._planned_writes(meta, session_dir, mapper, project_dir, record, scope)

        yield f"{meta.cli_id}  {meta.desktop.get('title', '')}"
        yield f"  cwd    {meta.source_cwd} -> {target_cwd}"
        if record["cwd"] != target_cwd:
            yield f"  note   the sidebar entry opens in {record['cwd']}"
        if not Path(target_cwd).is_dir():
            yield "  warn   that folder does not exist here yet; create or clone it before resuming"
        for write in writes:
            yield _write(write, options)

    def _planned_writes(
        self,
        meta: _Meta,
        session_dir: Path,
        mapper: PathMapper,
        project_dir: Path,
        record: dict[str, Any],
        scope: str,
    ) -> list[_PendingWrite]:
        def rewrite(path: Path) -> bytes:
            return mapper.rewrite_bytes(path.read_bytes(), path.suffix)

        projects = project_dir.parent
        file_history = self.claude_home / "file-history"
        side_notes = self.desktop_home / "side-session-notes"
        plans = self.claude_home / "plans"
        sessions_root = self.desktop_home / SESSIONS_DIR
        trees: list[tuple[str, Path, Path, Transform]] = [
            ("session", project_dir / meta.cli_id, projects, rewrite),
            ("memory", project_dir / "memory", projects, rewrite),
            ("plans", plans, plans, rewrite),
            # Rewind snapshots are copies of your files: rewriting them would corrupt them.
            ("file-history", file_history / meta.cli_id, file_history, Path.read_bytes),
            ("side-notes", side_notes / meta.local_id, side_notes, rewrite),
        ]
        transcript = rewrite(session_dir / "transcript.jsonl")
        writes = [_PendingWrite(project_dir / f"{meta.cli_id}.jsonl", transcript, projects)]
        for name, dest, root, transform in trees:
            src = session_dir / name
            writes += [
                _PendingWrite(dest / path.relative_to(src), transform(path), root)
                for path in _regular_files(src)
            ]
        # The sidebar record goes last, so the app never lists a half-imported session.
        sidebar = sessions_root / scope / f"{meta.local_id}.json"
        writes.append(_PendingWrite(sidebar, json.dumps(record, indent=2).encode(), sessions_root))
        for write in writes:
            if not write.dest.resolve().is_relative_to(write.root.resolve()):
                raise RelayError(f"refusing to write outside {write.root}: {write.dest}")
        return writes

    def _target_scope(self, source_scope: str, requested: str | None) -> str:
        if requested:
            return _valid(SCOPE_RE, requested, "--scope (expected ACCOUNT/ORG)")
        root = self.desktop_home / SESSIONS_DIR
        candidates = (
            f"{path.parent.name}/{path.name}" for path in root.glob("*/*") if path.is_dir()
        )
        existing = sorted(scope for scope in candidates if SCOPE_RE.fullmatch(scope))
        if source_scope in existing:
            return source_scope
        if len(existing) == 1:
            return existing[0]
        hint = f"one of: {', '.join(existing)}" if existing else "ACCOUNT/ORG"
        raise RelayError(
            "cannot tell which desktop account/org folder to use; sign in to the Claude "
            f"desktop app once, or pass --scope ({hint})"
        )


# --- helpers ------------------------------------------------------------------------------


def _allowlisted(data: dict[str, Any]) -> dict[str, Any]:
    """Known sidebar fields holding the expected type; nested objects may only hold strings."""
    kept = {}
    for key, value in data.items():
        expected = DESKTOP_FIELDS.get(key)
        if expected is None or not isinstance(value, expected):
            continue
        if isinstance(value, dict) and not all(isinstance(item, str) for item in value.values()):
            continue
        kept[key] = value
    return kept


def _from_millis(value: object) -> datetime:
    if not isinstance(value, int | float):
        return EPOCH
    try:
        return datetime.fromtimestamp(value / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return EPOCH


def _valid(pattern: re.Pattern[str], value: object, what: str) -> str:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    raise RelayError(f"invalid {what}: {value!r}")


def _absolute(value: object, what: str) -> str:
    if isinstance(value, str) and value.startswith("/") and "\0" not in value:
        return value
    raise RelayError(f"invalid {what}: {value!r}")


def _scan(transcript: Path) -> tuple[list[str], list[str]]:
    """Plan slugs and working directories mentioned in a transcript, in first-seen order."""
    slugs: dict[str, None] = {}
    cwds: dict[str, None] = {}
    with transcript.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            for key, seen in (("slug", slugs), ("cwd", cwds), ("relocatedCwd", cwds)):
                if isinstance(value := entry.get(key), str):
                    seen[value] = None
    return [slug for slug in slugs if SLUG_RE.fullmatch(slug)], list(cwds)


def _source_cwd(candidates: list[object], project_dir: str) -> str:
    """The working directory Claude Code derived the transcript's project folder from."""
    paths = [path for path in candidates if isinstance(path, str) and path.startswith("/")]
    for path in paths:
        if encode_project_dir(path) == project_dir:
            return path
    if not paths:
        raise RelayError(f"cannot tell which folder project {project_dir} belongs to")
    # Hashed (very long) folder name: the session's own cwd is the best guess.
    log.warning(
        "project folder %s does not match any known cwd; assuming %s", project_dir, paths[0]
    )
    return paths[0]


def _regular_files(root: Path) -> Iterator[Path]:
    """Regular files under ``root``. Symlinks, and whatever they point to, are skipped."""
    if root.is_symlink() or not root.is_dir():
        return
    for folder, _dirs, files in root.walk():
        for name in sorted(files):
            path = folder / name
            if path.is_file() and not path.is_symlink():
                yield path


def _copy_tree(src: Path, dst: Path) -> None:
    for path in _regular_files(src):
        _copy_file(path, dst / path.relative_to(src))


def _copy_file(src: Path, dst: Path) -> None:
    if src.is_file() and not src.is_symlink():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def _write(write: _PendingWrite, options: ImportOptions) -> str:
    """Atomically write an owner-only file; existing files are only replaced with --force."""
    dest, data = write.dest, write.data
    if dest.exists() and not options.force:
        return f"  skip   {dest} (exists; --force overwrites)"
    if not options.dry_run:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            Path(tmp).replace(dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return f"  write  {dest}"

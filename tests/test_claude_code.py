import json
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from relay import RelayError
from relay.bundle import Manifest, open_bundle, write_bundle
from relay.cli import main
from relay.paths import PathMapper
from relay.providers.base import ImportOptions
from relay.providers.claude_code import ClaudeCodeProvider, _allowlisted, encode_project_dir

ACCOUNT = "11111111-1111-4111-8111-111111111111"
ORG = "22222222-2222-4222-8222-222222222222"
SCOPE = f"{ACCOUNT}/{ORG}"
CLI_ID = "33333333-3333-4333-8333-333333333333"
LOCAL_ID = "local_44444444-4444-4444-8444-444444444444"
SLUG = "brave-little-plan"


@dataclass(frozen=True)
class Machine:
    """A fake home folder laid out the way Claude Code and the desktop app use it."""

    home: Path

    @property
    def claude(self) -> Path:
        return self.home / ".claude"

    @property
    def desktop(self) -> Path:
        return self.home / "Library" / "Application Support" / "Claude"

    @property
    def sessions(self) -> Path:
        return self.desktop / "claude-code-sessions"

    def provider(self) -> ClaudeCodeProvider:
        return ClaudeCodeProvider(claude_home=self.claude, desktop_home=self.desktop)


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return path


def make_source(home: Path) -> Machine:
    machine = Machine(home)
    cwd = f"{home}/work/app"
    project = machine.claude / "projects" / encode_project_dir(cwd)
    session_dir = project / CLI_ID
    records = [
        {"type": "user", "cwd": cwd, "slug": SLUG, "message": {"content": f"open {cwd}/main.py"}},
        {
            "type": "file-history-snapshot",
            "snapshot": {"trackedFileBackups": {f"{cwd}/main.py": {}}},
        },
    ]
    lines = [json.dumps(record) for record in records] + [f"garbage {cwd}"]
    _write(project / f"{CLI_ID}.jsonl", "\n".join(lines) + "\n")
    _write(session_dir / "tool-results" / "out.txt", f"saved to {session_dir}/tool-results/out.txt")
    _write(session_dir / "subagents" / "agent-1.jsonl", json.dumps({"cwd": cwd}) + "\n")
    _write(project / "memory" / "MEMORY.md", f"lives in {cwd}")
    _write(machine.claude / "file-history" / CLI_ID / "abc@v1", f"raw {cwd}")
    _write(machine.claude / "plans" / f"{SLUG}.md", f"plan for {cwd}")
    _write(machine.claude / "plans" / "unrelated.md", "other session")
    _write(machine.desktop / "side-session-notes" / LOCAL_ID / "note.md", f"note {cwd}")
    secret = _write(home / "secret.txt", "TOP SECRET")
    (session_dir / "tool-results" / "leak.txt").symlink_to(secret)

    desktop_record = {
        "sessionId": LOCAL_ID,
        "cliSessionId": CLI_ID,
        "cwd": cwd,
        "originCwd": cwd,
        "folderPlace": {"cwd": cwd, "realPath": cwd},
        "title": "Fix the thing",
        "isArchived": False,
        "lastActivityAt": 1_700_000_000_000,
        "permissionMode": "bypassPermissions",
        "remoteMcpServersConfig": [{"url": "https://mcp.example.com", "token": "t0ken"}],
        "enabledMcpTools": {"x:y": True},
    }
    _write(machine.sessions / SCOPE / f"{LOCAL_ID}.json", json.dumps(desktop_record))
    _write(machine.sessions / SCOPE / "deleted_44444444-4444-4444-8444-000000000000", "{}")
    never_started = {"sessionId": "local_55555555-5555-4555-8555-555555555555"}
    _write(
        machine.sessions / SCOPE / "local_55555555-5555-4555-8555-555555555555.json",
        json.dumps(never_started),
    )
    return machine


def make_target(home: Path, scopes: tuple[str, ...] = (SCOPE,)) -> Machine:
    machine = Machine(home)
    for scope in scopes:
        (machine.sessions / scope).mkdir(parents=True)
    (home / "code" / "app").mkdir(parents=True)
    return machine


def export_bundle(source: Machine, out: Path) -> Path:
    staging = out.parent / "staging"
    staging.mkdir(parents=True)
    exported = source.provider().export([LOCAL_ID], staging)
    manifest = Manifest(
        "claude-code", str(source.home), "2026-01-01T00:00:00+00:00", tuple(exported)
    )
    write_bundle(staging, manifest, out)
    return out


def import_bundle(
    target: Machine, bundle: Path, mapper: PathMapper, **options: object
) -> list[str]:
    with open_bundle(bundle) as (_manifest, root):
        return list(target.provider().import_(root, mapper, ImportOptions(**options)))


@pytest.fixture
def setup(tmp_path: Path) -> tuple[Machine, Machine, Path, PathMapper]:
    source = make_source(tmp_path / "old")
    target = make_target(tmp_path / "new")
    bundle = export_bundle(source, tmp_path / "out" / "sessions.tar.gz")
    mapper = PathMapper(
        [(f"{source.home}/work", f"{target.home}/code"), (str(source.home), str(target.home))]
    )
    return source, target, bundle, mapper


def test_list_skips_tombstones_and_never_started_sessions(tmp_path: Path) -> None:
    sessions = make_source(tmp_path / "old").provider().list_sessions()
    assert [(s.id, s.title, s.archived) for s in sessions] == [(CLI_ID, "Fix the thing", False)]


def test_export_rejects_unknown_ids(tmp_path: Path) -> None:
    with pytest.raises(RelayError, match="unknown session"):
        make_source(tmp_path / "old").provider().export(["nope"], tmp_path)


def test_export_keeps_secrets_and_settings_behind(setup: tuple) -> None:
    _source, _target, bundle, _mapper = setup
    with open_bundle(bundle) as (_manifest, root):
        session = root / "claude-code" / CLI_ID
        meta = json.loads((session / "session.json").read_text())
        assert set(meta["desktop"]).isdisjoint(
            {"permissionMode", "remoteMcpServersConfig", "enabledMcpTools"}
        )
        assert not (session / "session" / "tool-results" / "leak.txt").exists()
        assert sorted(p.name for p in (session / "plans").iterdir()) == [f"{SLUG}.md"]


def test_import_rewrites_paths_into_target_layout(setup: tuple) -> None:
    source, target, bundle, mapper = setup
    import_bundle(target, bundle, mapper)

    new_cwd = f"{target.home}/code/app"
    project = target.claude / "projects" / encode_project_dir(new_cwd)
    lines = (project / f"{CLI_ID}.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["cwd"] == new_cwd
    assert json.loads(lines[1])["snapshot"]["trackedFileBackups"] == {f"{new_cwd}/main.py": {}}
    assert lines[2] == f"garbage {source.home}/work/app"  # not JSON: left untouched
    tool_result = (project / CLI_ID / "tool-results" / "out.txt").read_text()
    assert tool_result == f"saved to {project}/{CLI_ID}/tool-results/out.txt"
    assert json.loads((project / CLI_ID / "subagents" / "agent-1.jsonl").read_text()) == {
        "cwd": new_cwd
    }
    assert (project / "memory" / "MEMORY.md").read_text() == f"lives in {new_cwd}"
    assert (target.claude / "plans" / f"{SLUG}.md").read_text() == f"plan for {new_cwd}"
    note = target.desktop / "side-session-notes" / LOCAL_ID / "note.md"
    assert note.read_text() == f"note {new_cwd}"
    raw = target.claude / "file-history" / CLI_ID / "abc@v1"
    assert raw.read_text() == f"raw {source.home}/work/app"  # snapshots are never rewritten

    record_path = target.sessions / SCOPE / f"{LOCAL_ID}.json"
    record = json.loads(record_path.read_text())
    assert record["cwd"] == record["folderPlace"]["cwd"] == new_cwd
    assert record["title"] == "Fix the thing"
    assert "permissionMode" not in record
    assert stat.S_IMODE(record_path.stat().st_mode) == 0o600


def test_dry_run_writes_nothing(setup: tuple) -> None:
    _source, target, bundle, mapper = setup
    report = import_bundle(target, bundle, mapper, dry_run=True)
    assert any(line.startswith("  write") for line in report)
    assert not (target.claude / "projects").exists()
    assert not any((target.sessions / SCOPE).iterdir())


def test_reimport_skips_existing_files_unless_forced(setup: tuple) -> None:
    _source, target, bundle, mapper = setup
    import_bundle(target, bundle, mapper)
    again = import_bundle(target, bundle, mapper)
    assert not any(line.startswith("  write") for line in again)
    forced = import_bundle(target, bundle, mapper, force=True)
    assert not any(line.startswith("  skip") for line in forced)


def test_ambiguous_desktop_scope_fails_before_writing(tmp_path: Path) -> None:
    other = "99999999-9999-4999-8999-999999999999"
    source = make_source(tmp_path / "old")
    target = make_target(tmp_path / "new", scopes=(f"{ACCOUNT}/{other}", f"{other}/{ORG}"))
    bundle = export_bundle(source, tmp_path / "out" / "sessions.tar.gz")
    with pytest.raises(RelayError, match="could not be imported"):
        import_bundle(target, bundle, PathMapper([(str(source.home), str(target.home))]))
    assert not (target.claude / "projects").exists()

    import_bundle(
        target,
        bundle,
        PathMapper([(str(source.home), str(target.home))]),
        scope=f"{ACCOUNT}/{other}",
    )
    assert (target.sessions / ACCOUNT / other / f"{LOCAL_ID}.json").exists()


def test_tampered_session_metadata_is_rejected(setup: tuple, tmp_path: Path) -> None:
    _source, target, _bundle, mapper = setup
    staging = tmp_path / "evil"
    session = staging / "claude-code" / CLI_ID
    meta = {
        "desktop": {"sessionId": "local_../../x", "cliSessionId": CLI_ID},
        "scope": SCOPE,
        "source_cwd": "/Users/old/work/app",
        "source_claude_home": "/Users/old/.claude",
        "source_project_dir": "-Users-old-work-app",
    }
    _write(session / "session.json", json.dumps(meta))
    _write(session / "transcript.jsonl", "")
    report = []
    with pytest.raises(RelayError):
        report.extend(target.provider().import_(staging, mapper, ImportOptions()))
    assert not (target.claude / "projects").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="desktop layout is macOS-only")
def test_cli_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    source = make_source(tmp_path / "old")
    target = make_target(tmp_path / "new")
    bundle = tmp_path / "sessions.tar.gz"

    monkeypatch.setenv("HOME", str(source.home))
    assert main(["list"]) == 0
    assert CLI_ID in capsys.readouterr().out
    assert main(["export", "-o", str(bundle)]) == 1  # nothing selected
    assert main(["export", "--project", f"{source.home}/work", "-o", str(bundle)]) == 0

    monkeypatch.setenv("HOME", str(target.home))
    mapping = f"{source.home}/work={target.home}/code"
    assert main(["import", str(bundle), "--map", mapping, "--dry-run"]) == 0
    assert not (target.claude / "projects").exists()
    assert main(["import", str(bundle), "--map", mapping]) == 0
    project = target.claude / "projects" / encode_project_dir(f"{target.home}/code/app")
    assert (project / f"{CLI_ID}.jsonl").exists()
    assert main(["import", str(tmp_path / "missing.tar.gz")]) == 1


def test_encode_project_dir_counts_utf16_units_like_claude_code() -> None:
    assert encode_project_dir("/Users/a/.claude/x_y") == "-Users-a--claude-x-y"
    assert encode_project_dir("/Users/\U0001f680ş") == "-Users----"


def test_allowlist_drops_unknown_keys_and_wrong_types() -> None:
    record = {
        "title": "ok",
        "isArchived": "yes",
        "folderPlace": {"cwd": "/a", "nested": {"x": 1}},
        "permissionMode": "bypassPermissions",
        "lastActivityAt": 1,
    }
    assert _allowlisted(record) == {"title": "ok", "lastActivityAt": 1}


def test_too_long_target_path_fails_only_that_session(setup: tuple) -> None:
    source, target, bundle, _mapper = setup
    long_folder = f"{target.home}/{'x' * 250}"
    mapper = PathMapper([(f"{source.home}/work/app", long_folder)])
    with pytest.raises(RelayError, match="could not be imported"):
        import_bundle(target, bundle, mapper)
    assert not (target.claude / "projects").exists()


def test_bogus_timestamp_does_not_break_listing(tmp_path: Path) -> None:
    source = make_source(tmp_path / "old")
    record_path = source.sessions / SCOPE / f"{LOCAL_ID}.json"
    record = json.loads(record_path.read_text())
    record_path.write_text(json.dumps({**record, "lastActivityAt": 1e300}))
    assert source.provider().list_sessions()[0].updated_at.year == 1970

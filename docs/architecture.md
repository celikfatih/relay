# Architecture

`relay` is a small, layered CLI. Each module has one job, and tool-specific knowledge
lives only in a provider.

```
cli.py ──────────► bundle.py      pack / safely unpack the bundle file, manifest
   │                paths.py       PathMapper: prefix rewriting for text, JSON, files
   ▼
providers/__init__.py   PROVIDERS registry  {"claude-code": ClaudeCodeProvider}
providers/base.py       Provider Protocol, SessionInfo, ImportOptions
providers/claude_code.py  everything Claude-specific (file locations, ids, allow-list)
```

| Module | Responsibility | Knows about Claude? |
|---|---|---|
| `relay/__init__.py` | `RelayError` (user-facing error), `read_json` | no |
| `paths.py` | Rewriting absolute path prefixes | no |
| `bundle.py` | Bundle format, safe write/open, manifest validation | no |
| `providers/base.py` | The provider contract | no |
| `providers/claude_code.py` | Where Claude Code keeps sessions and how to restore them | yes |
| `cli.py` | Argument parsing, selection, wiring, output | no |

Dependencies point downwards only: providers depend on `paths` and `base`, never on
`cli` or `bundle`; `bundle` and `paths` depend on nothing but the standard library.

## Data flow

**Export** (source machine)

1. `cli` asks the provider for sessions (`list_sessions`) and resolves the selection
   (ids, `--project`, `--all`).
2. The provider copies each session's files, unchanged, into a private staging folder,
   dropping anything that must not leave the machine (settings, symlinks).
3. `bundle.write_bundle` adds `manifest.json` and packs the staging folder into an
   owner-only `.tar.gz`.

**Import** (target machine)

1. `bundle.open_bundle` validates and unpacks the archive into a private temporary
   folder and returns the parsed `Manifest`.
2. `cli` builds a `PathMapper` from the user's `--map` rules plus `source_home → home`,
   and looks up the provider named in the manifest.
3. The provider validates each staged session, rewrites paths and writes the files into
   the tool's storage, yielding progress lines. It raises `RelayError` at the end if any
   session failed.

Rewriting happens on import because only the target machine knows its own paths, and
it keeps the bundle a faithful copy of the source.

## Bundle format (version 1)

A gzip-compressed tar archive:

```
manifest.json
<provider-name>/...        owned and laid out by the provider
```

```json
{
  "provider": "claude-code",
  "source_home": "/Users/olduser",
  "created_at": "2026-11-23T09:00:10+00:00",
  "sessions": ["<id>", "..."],
  "format_version": 1
}
```

All members are regular files with mode `0600` and no owner names. Anything else
(links, devices, absolute or `..` paths) is rejected on import. Changing the layout in
an incompatible way means bumping `FORMAT_VERSION`.

### Claude Code layout

```
claude-code/<cli-session-id>/
    session.json      allow-listed desktop sidebar record + facts needed for import
    transcript.jsonl  ~/.claude/projects/<project>/<id>.jsonl
    session/          ~/.claude/projects/<project>/<id>/
    memory/           ~/.claude/projects/<project>/memory/
    plans/            ~/.claude/plans/<slug>.md
    file-history/     ~/.claude/file-history/<id>/
    side-notes/       <desktop>/side-session-notes/local_<id>/
```

`session.json` stores `scope` (the desktop `<account>/<org>` folder), `source_cwd`,
`source_claude_home` and `source_project_dir`. On import the provider:

- maps `source_cwd` to the new working folder and derives the project folder name the
  way Claude Code does (every non-alphanumeric UTF-16 code unit becomes `-`, so an emoji
  becomes `--`);
- adds a per-session mapping from the old project folder to the new one, so references
  to saved tool results and memory files keep pointing at real files;
- picks the desktop scope: `--scope`, else the source scope if it exists, else the only
  scope present, else fails with the list of candidates;
- plans every write first (validation, path rewriting, inside-root checks) and only then
  touches the disk, so a session that fails validation leaves nothing behind;
- writes the desktop sidebar record last, so the app never lists a half-imported session.

A failure in one session (`RelayError`, `OSError`, `ValueError`) is reported as an
`error` line and the remaining sessions are still imported; the command then exits 1.

## Key design decisions

- **Structural JSON rewriting.** Transcripts are JSON Lines. Rewriting parsed strings
  (keys included) instead of raw text means a new path containing `"` or `\` can never
  corrupt a line. Lines that are not JSON are left untouched rather than guessed at.
- **One-pass, longest-prefix, boundary-aware regex.** Specific rules beat general ones,
  rules never chain, and `/Users/a` never matches inside `/Users/ab`.
- **Allow-list, not deny-list.** Desktop records contain machine-specific and
  security-relevant settings whose set grows with every app release. Only known-safe
  fields are carried, and the allow-list is re-applied on import.
- **Untrusted bundle.** The importer never uses archive paths as destinations directly;
  destinations come from validated ids and are checked to stay inside their root.
- **No dependencies.** `argparse`, `tarfile`, `json`, `re` and `pathlib` cover
  everything, which keeps the attack surface and the install trivial.

## Adding another tool

1. Create `src/relay/providers/<tool>.py` with a class that satisfies `Provider`
   (`providers/base.py`):

   ```python
   class MyToolProvider:
       name = "my-tool"  # also the folder name inside the bundle

       def list_sessions(self) -> list[SessionInfo]: ...
       def export(self, session_ids: Sequence[str], staging: Path) -> list[str]: ...
       def import_(
           self, staging: Path, mapper: PathMapper, options: ImportOptions
       ) -> Iterator[str]: ...
   ```

   The constructor must work without arguments (use the real locations by default) and
   should accept those locations as optional parameters so tests can use temporary
   folders.

2. Register it in `src/relay/providers/__init__.py`:

   ```python
   PROVIDERS = {ClaudeCodeProvider.name: ClaudeCodeProvider, MyToolProvider.name: MyToolProvider}
   ```

   `relay list/export --provider my-tool` work immediately, and `relay import` picks
   the provider from the bundle's manifest.

3. Follow the same rules as the Claude provider:
   - export copies only regular files that belong to the selected sessions, never
     follows symlinks, and strips settings or credentials;
   - import validates every value read from the bundle before using it in a path,
     rewrites content with `mapper.rewrite_bytes`, writes atomically with owner-only
     permissions, refuses to overwrite without `options.force`, and writes nothing when
     `options.dry_run` is set;
   - per-session problems become a progress line plus a final `RelayError`, so one bad
     session does not block the rest.

4. Add tests that build a fake source and target home (see `tests/test_claude_code.py`)
   and cover a round trip, dry run, re-import without `--force`, and a tampered bundle.

## Supporting another operating system

Two places are platform-specific today:

- `default_desktop_home()` in `providers/claude_code.py`, which only knows the macOS
  location of the desktop app's data folder;
- `PathMapper`, which treats paths as POSIX paths. Windows support would need
  drive-letter and backslash-aware boundaries (and JSON-escaped backslashes in raw text).

## Known follow-ups

- `TODO(security)` in `bundle.py`: optional passphrase encryption (scrypt + AES-GCM),
  which needs a crypto dependency.

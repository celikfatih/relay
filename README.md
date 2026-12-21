# relay

Move selected **Claude Code desktop sessions** from one Mac to another, even when the
two machines use different user names or keep projects in different folders.

`relay` copies only session data (conversations and what belongs to them). Your agents,
skills, commands, plugins, hooks, MCP servers and settings stay behind, so the new
machine can be set up from scratch.

- Python 3.12+, managed with [uv](https://docs.astral.sh/uv/). No runtime dependencies.
- Offline: no network access, no subprocesses.
- Built so that other tools' sessions can be added later (see [docs/architecture.md](docs/architecture.md)).

## How it works

```
old Mac                          any secure channel                 new Mac
relay export  ──►  sessions.tar.gz  ──────────────────────►  relay import --map OLD=NEW
(copy as is,        (owner-only file)                        (rewrite paths, write into
 strip settings)                                              ~/.claude and the desktop app)
```

Path rewriting happens on import, where the new paths are known. Every absolute path
in the session (working folder, file paths in tool calls and results, file-history keys,
desktop sidebar record) is rewritten using your `--map` rules plus an automatic
"old home folder → new home folder" rule.

## What is migrated

| Data | Source location | Notes |
|---|---|---|
| Conversation transcript | `~/.claude/projects/<project>/<id>.jsonl` | paths rewritten |
| Subagent transcripts, saved tool results, custom title | `~/.claude/projects/<project>/<id>/` | paths rewritten |
| Desktop sidebar entry (title, folder, model, archived, timestamps) | `~/Library/Application Support/Claude/claude-code-sessions/<account>/<org>/local_<id>.json` | only allow-listed fields; paths rewritten |
| Plan files | `~/.claude/plans/<slug>.md` | paths rewritten |
| Side-session notes | `~/Library/Application Support/Claude/side-session-notes/local_<id>/` | paths rewritten |
| Rewind checkpoints (file-history) | `~/.claude/file-history/<id>/` | copied byte-for-byte |
| Project memory | `~/.claude/projects/<project>/memory/` | shared by all sessions of a project; paths rewritten |

**Not migrated:** agents, skills, commands, plugins, hooks, `settings.json`, MCP server
configuration and tool toggles, connector state, permission modes, prompt history,
worktrees, and the project folders themselves. Clone or copy your repositories to the
new Mac separately.

`CLAUDE_CONFIG_DIR` is honored on both machines if you use a non-default Claude folder.

## Install

Copy or clone this folder to **both** Macs, then either run it in place:

```bash
uv run relay --help
```

or install it as a command:

```bash
uv tool install .
```

uv downloads a suitable Python automatically if the system one is too old.

## Step by step

### 1. On the old Mac: pick and export sessions

```bash
relay list
```

Each line shows the session id, last activity, whether it is archived, its title and
its folder. Export by id, by project folder, or everything:

```bash
relay export 0b9c3f2e-5d41-4c8a-9e7f-2a6b1d3c4e5f 7e2d1a90-3b4c-4f5e-8a6b-9c0d1e2f3a4b -o sessions.tar.gz
```

```bash
relay export --project ~/projects/api -o sessions.tar.gz
```

```bash
relay export --all -o sessions.tar.gz
```

Both the CLI session id and the desktop `local_…` id are accepted.

### 2. Move the bundle

Use an encrypted channel: AirDrop, an encrypted external disk, or `scp`. Do not put it
in shared or cloud-synced folders. See [Security](#security).

### 3. On the new Mac: prepare

1. Open the Claude desktop app, sign in with the same account, then **quit it** (⌘Q).
   This creates the account folder `relay` imports into, and keeps the app from
   overwriting its session list while you import.
2. Clone or copy the project folders to where you want them.

### 4. Preview the import

```bash
relay import sessions.tar.gz --map /Users/olduser/projects=/Users/newuser/work --dry-run
```

The output lists the active path mappings, each session's old and new folder, a warning
if a folder does not exist yet, and every file that would be written or skipped.

### 5. Import and reopen the app

```bash
relay import sessions.tar.gz --map /Users/olduser/projects=/Users/newuser/work
```

Reopen the Claude desktop app: the sessions appear in the sidebar. From a terminal you
can also resume one with `claude --resume <id>` inside its (new) project folder.

Finally, **delete the bundle** on both machines.

## Path mapping rules

- `--map OLD=NEW` takes absolute paths and can be repeated.
- `relay` always adds `<old home> → <new home>` (for example `/Users/olduser → /Users/newuser`),
  so with identical folder layouts below the home folder you need no `--map` at all.
- The **longest matching prefix wins**, so a specific rule beats the home-folder rule:

  | Rules | `/Users/olduser/projects/api/main.py` becomes |
  |---|---|
  | automatic only | `/Users/newuser/projects/api/main.py` |
  | `--map /Users/olduser/projects=/Users/newuser/work` | `/Users/newuser/work/api/main.py` |

- A prefix only matches whole path components: `/Users/old` never touches
  `/Users/oldest` or `/Users/old.bak`.
- Each piece of text is rewritten in a single pass, so rules never chain
  (`/a=/b` and `/b=/c` turn `/a/x` into `/b/x`, not `/c/x`).
- JSON is rewritten structurally, so the result is always valid JSON. Transcript lines
  that are not valid JSON and binary files are left untouched. Rewind checkpoints are
  copies of your files and are never rewritten.
- To keep a subfolder unchanged while remapping its parent, map it to itself:
  `--map /Users/old/shared=/Users/old/shared`.

## Command reference

```
relay list   [--provider claude-code]
relay export [ID ...] [--project PATH | --all] -o FILE [--provider claude-code]
relay import FILE [--map OLD=NEW ...] [--scope ACCOUNT/ORG] [--dry-run] [--force]
```

| Option | Meaning |
|---|---|
| `--map OLD=NEW` | Rewrite the absolute path prefix `OLD` to `NEW`. Repeatable. |
| `--dry-run` | Print what would happen; write nothing. |
| `--force` | Overwrite files that already exist. Without it, existing files are skipped, so running an import twice is safe. |
| `--scope ACCOUNT/ORG` | The desktop app's `claude-code-sessions/<account>/<org>` folder to import into. Detected automatically when it is the same as on the old Mac or when only one exists. |

Exit status is `0` on success and `1` on any error (one line on stderr, no traceback).
If some sessions in a bundle fail, the others are still imported and the exit status is `1`.

## Security

- **Bundles contain your conversations**, including anything that appeared in tool
  output (file contents, environment variables, tokens). Treat a bundle like a password
  file: it is created owner-only (`0600`), never overwrites an existing file, and should
  travel over an encrypted channel and be deleted after import. Built-in passphrase
  encryption is planned (marked `TODO(security)` in `src/relay/bundle.py`).
- **Settings never travel.** The desktop sidebar record is filtered through an
  allow-list on export *and* again on import. MCP server configuration, tool toggles,
  connector state, environment ids and the permission mode are dropped, so a session that
  ran with relaxed permissions does not silently get them back on the new machine.
- **Nothing outside the session is read.** Symlinks are never followed or packed, so a
  link inside a session folder cannot pull other files into the bundle.
- **Imports treat the bundle as untrusted.** Links and special files are refused, the
  unpacked size and entry count are capped, extraction uses Python's `tarfile` `data`
  filter into a private temporary folder, every id, folder name and sidebar field from
  the bundle is validated (name *and* type), and each destination must resolve inside
  its target folder. File names from the archive are never used as destinations directly.
- **Only import bundles you created yourself.** A bundle is a conversation history: a
  forged one could plant misleading context or memory files for the agent to read when
  you resume it. The dry run shows every folder and file before anything is written.
- **Writes are safe.** Each session is fully validated and rewritten in memory before its
  first file is written. Files are written atomically (temporary file + rename) with
  owner-only permissions, and nothing is overwritten without `--force`.
- **No network, no subprocesses, no third-party runtime code.** Keep the Python patch
  level current (uv-managed Pythons are), since bundle extraction relies on `tarfile`.

## Limitations and troubleshooting

- **macOS only** for now (the desktop app's folder layout is only known for macOS).
  Paths are treated as POSIX paths.
- **Very long folder paths:** Claude Code shortens project folder names longer than 200
  characters with a hash `relay` cannot reproduce. Such sessions are reported as errors;
  choose a shorter target folder with `--map`.
- **"cannot tell which desktop account/org folder to use":** open the desktop app on the
  new Mac and sign in once, or pass `--scope` with one of the listed folders.
- **"that folder does not exist here yet":** the session is imported, but clone or copy
  the project to the new folder before resuming it.
- **Session missing from the sidebar:** quit and reopen the desktop app; it reads the
  session list on start-up.
- Sessions that were created but never started (no conversation) are not listed.
- Worktree sessions are migrated like any other session, but the worktree itself is not
  recreated.

## Development

```bash
uv sync
```

```bash
uv run pytest
```

```bash
uv run ruff check && uv run ruff format --check
```

The tests build fake source and target home folders, so they never touch your real data.
See [docs/architecture.md](docs/architecture.md) for the design and for adding support
for another tool.

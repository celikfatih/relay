"""Command-line entry point: ``relay list | export | import``."""

import argparse
import logging
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from relay import RelayError
from relay.bundle import Manifest, open_bundle, write_bundle
from relay.paths import PathMapper, parse_mapping
from relay.providers import PROVIDERS, ImportOptions, Provider

DEFAULT_PROVIDER = "claude-code"
TITLE_WIDTH = 48
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _show(text: str) -> None:
    """Print text that may come from session data, with terminal control characters masked."""
    print(_CONTROL_CHARS.sub("?", text))


def _list(args: argparse.Namespace) -> None:
    for session in PROVIDERS[args.provider]().list_sessions():
        archived = "archived" if session.archived else ""
        title = session.title[:TITLE_WIDTH]
        _show(
            f"{session.id}  {session.updated_at.astimezone():%Y-%m-%d %H:%M}  {archived:<8}  "
            f"{title:<{TITLE_WIDTH}}  {session.cwd}"
        )


def _select(provider: Provider, args: argparse.Namespace) -> list[str]:
    if args.ids:
        if args.all or args.project:
            raise RelayError("give session ids, --project or --all, not a combination")
        return args.ids
    if not (args.all or args.project):
        raise RelayError("nothing selected: give session ids, --project PATH or --all")
    sessions = provider.list_sessions()
    if args.project:
        prefix = os.path.abspath(os.path.expanduser(args.project))  # noqa: PTH100, PTH111
        sessions = [s for s in sessions if s.cwd == prefix or s.cwd.startswith(f"{prefix}/")]
    if not sessions:
        raise RelayError("no sessions matched")
    return [session.id for session in sessions]


def _export(args: argparse.Namespace) -> None:
    if args.output.exists():  # checked again atomically when the file is created
        raise RelayError(f"{args.output} already exists; refusing to overwrite it")
    provider = PROVIDERS[args.provider]()
    ids = _select(provider, args)
    with tempfile.TemporaryDirectory(prefix="relay-") as tmp:
        staging = Path(tmp)
        exported = provider.export(ids, staging)
        manifest = Manifest(
            provider=provider.name,
            source_home=str(Path.home()),
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            sessions=tuple(exported),
        )
        write_bundle(staging, manifest, args.output)
    print(f"exported {len(exported)} session(s) to {args.output}")
    print("note: the bundle may contain secrets from your sessions. Move it over an")
    print("      encrypted channel (AirDrop, encrypted disk) and delete it after importing.")


def _import(args: argparse.Namespace) -> None:
    user_mappings = [parse_mapping(spec) for spec in args.map]
    with open_bundle(args.bundle) as (manifest, root):
        if manifest.provider not in PROVIDERS:
            raise RelayError(f"this bundle is for an unsupported tool: {manifest.provider!r}")
        # User mappings come first so they win over the automatic home-folder mapping.
        mapper = PathMapper([*user_mappings, (manifest.source_home, str(Path.home()))])
        options = ImportOptions(dry_run=args.dry_run, force=args.force, scope=args.scope)
        count = len(manifest.sessions)
        print(f"bundle: {count} {manifest.provider} session(s), created {manifest.created_at}")
        print("path mappings (longest match wins):")
        for old, new in mapper.mappings.items():
            print(f"  {old} -> {new}")
        for line in PROVIDERS[manifest.provider]().import_(root, mapper, options):
            _show(line)
    if args.dry_run:
        print("dry run: nothing was written")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="relay", description="Move AI coding-assistant sessions between machines."
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    provider_help = f"tool whose sessions to use (default: {DEFAULT_PROVIDER})"

    listing = commands.add_parser("list", help="list sessions on this machine")
    listing.add_argument(
        "--provider", choices=sorted(PROVIDERS), default=DEFAULT_PROVIDER, help=provider_help
    )
    listing.set_defaults(handler=_list)

    export = commands.add_parser("export", help="write selected sessions to a bundle file")
    export.add_argument("ids", nargs="*", metavar="ID", help="session ids shown by `relay list`")
    export.add_argument(
        "--project", metavar="PATH", help="every session whose folder is PATH or below it"
    )
    export.add_argument("--all", action="store_true", help="every session")
    export.add_argument("-o", "--output", type=Path, required=True, help="bundle file to create")
    export.add_argument(
        "--provider", choices=sorted(PROVIDERS), default=DEFAULT_PROVIDER, help=provider_help
    )
    export.set_defaults(handler=_export)

    restore = commands.add_parser("import", help="import a bundle, rewriting paths")
    restore.add_argument("bundle", type=Path, help="bundle file created by `relay export`")
    restore.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="OLD=NEW",
        help="rewrite the absolute path prefix OLD to NEW (repeatable)",
    )
    restore.add_argument(
        "--scope",
        metavar="ACCOUNT/ORG",
        help="Claude desktop account/org folder to import into (auto-detected when unambiguous)",
    )
    restore.add_argument(
        "--dry-run", action="store_true", help="show what would happen, write nothing"
    )
    restore.add_argument("--force", action="store_true", help="overwrite files that already exist")
    restore.set_defaults(handler=_import)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(format="warning: %(message)s", level=logging.WARNING)
    try:
        args.handler(args)
    except (RelayError, OSError) as exc:
        print(f"relay: error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

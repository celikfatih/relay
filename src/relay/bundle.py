"""The bundle file: a gzip'd tar holding ``manifest.json`` plus provider-owned files.

Writing never overwrites an existing file and produces an owner-only (0600) archive.
Opening treats the archive as untrusted input: links and special files are refused,
the unpacked size is capped, and extraction uses tarfile's ``data`` filter into a
private temporary directory that is deleted afterwards.

TODO(security): optional passphrase encryption (e.g. scrypt + AES-GCM). It needs a
crypto dependency, so for now the bundle relies on file permissions and on being
moved over an encrypted channel (see README, "Security").
"""

import json
import os
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Self

from relay import RelayError, read_json

FORMAT_VERSION = 1
MANIFEST_NAME = "manifest.json"
MAX_BUNDLE_BYTES = 8 * 1024**3  # unpacked size; stops decompression bombs from filling the disk
MAX_BUNDLE_MEMBERS = 200_000  # bounds memory spent on archive headers


@dataclass(frozen=True)
class Manifest:
    provider: str
    source_home: str
    created_at: str
    sessions: tuple[str, ...]
    format_version: int = FORMAT_VERSION

    @classmethod
    def from_dict(cls, raw: object) -> Self:
        if not isinstance(raw, dict) or raw.get("format_version") != FORMAT_VERSION:
            raise RelayError("unsupported or corrupt bundle: unknown manifest format")
        texts = (raw.get("provider"), raw.get("source_home"), raw.get("created_at"))
        sessions = raw.get("sessions")
        if not all(isinstance(text, str) for text in texts) or not (
            isinstance(sessions, list) and all(isinstance(item, str) for item in sessions)
        ):
            raise RelayError("corrupt bundle: malformed manifest")
        provider, source_home, created_at = texts
        return cls(provider, source_home, created_at, tuple(sessions))


def _owner_only(info: tarfile.TarInfo) -> tarfile.TarInfo:
    return info.replace(uid=0, gid=0, uname="", gname="", mode=0o600, deep=False)


def write_bundle(staging: Path, manifest: Manifest, out: Path) -> None:
    """Pack the regular files under ``staging`` plus the manifest into ``out``."""
    (staging / MANIFEST_NAME).write_text(json.dumps(asdict(manifest), indent=2), encoding="utf-8")
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise RelayError(f"{out} already exists; refusing to overwrite it") from None
    try:
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
            for path in sorted(staging.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    arcname = path.relative_to(staging).as_posix()
                    tar.add(path, arcname=arcname, recursive=False, filter=_owner_only)
    except BaseException:
        out.unlink(missing_ok=True)
        raise


@contextmanager
def open_bundle(path: Path) -> Iterator[tuple[Manifest, Path]]:
    """Safely unpack ``path``; yields the validated manifest and the unpacked root."""
    try:
        tar = tarfile.open(path, mode="r:gz")  # noqa: SIM115 - closed by the `with` below
    except (OSError, tarfile.TarError) as exc:
        raise RelayError(f"cannot read bundle {path}: {exc}") from None
    with tar, tempfile.TemporaryDirectory(prefix="relay-") as tmp:
        try:
            members = tar.getmembers()
        except (OSError, EOFError, tarfile.TarError) as exc:  # truncated or corrupt archive
            raise RelayError(f"cannot read bundle {path}: {exc}") from None
        if len(members) > MAX_BUNDLE_MEMBERS:
            raise RelayError("bundle has too many entries")
        if any(not (member.isfile() or member.isdir()) for member in members):
            raise RelayError("bundle contains links or special files; refusing to open it")
        if sum(member.size for member in members) > MAX_BUNDLE_BYTES:
            raise RelayError("bundle is larger than the allowed maximum")
        try:
            tar.extractall(tmp, filter="data")
        except tarfile.FilterError as exc:
            raise RelayError(f"unsafe bundle entry rejected: {exc}") from None
        except (EOFError, tarfile.TarError) as exc:
            raise RelayError(f"cannot read bundle {path}: {exc}") from None
        root = Path(tmp)
        yield Manifest.from_dict(read_json(root / MANIFEST_NAME)), root

import io
import json
import stat
import tarfile
from dataclasses import asdict
from pathlib import Path

import pytest

from relay import RelayError, bundle
from relay.bundle import Manifest, open_bundle, write_bundle

MANIFEST = Manifest(
    provider="claude-code",
    source_home="/Users/old",
    created_at="2026-01-01T00:00:00+00:00",
    sessions=("s1",),
)


def _staging(tmp_path: Path) -> Path:
    staging = tmp_path / "staging"
    (staging / "p").mkdir(parents=True)
    (staging / "p" / "f.txt").write_text("hi")
    return staging


def _raw_bundle(path: Path, *members: tarfile.TarInfo, manifest: object = None) -> Path:
    """A hand-built bundle, for content `write_bundle` would never produce."""
    manifest_bytes = json.dumps(manifest or asdict(MANIFEST)).encode()
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo(bundle.MANIFEST_NAME)
        info.size = len(manifest_bytes)
        tar.addfile(info, io.BytesIO(manifest_bytes))
        for member in members:
            tar.addfile(member, io.BytesIO(b"x" * member.size) if member.isfile() else None)
    return path


def test_round_trip_is_owner_only_and_cleans_up(tmp_path: Path) -> None:
    out = tmp_path / "b.tar.gz"
    write_bundle(_staging(tmp_path), MANIFEST, out)

    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with tarfile.open(out) as tar:
        assert {m.mode for m in tar.getmembers()} == {0o600}
    with open_bundle(out) as (manifest, root):
        assert manifest == MANIFEST
        assert (root / "p" / "f.txt").read_text() == "hi"
    assert not root.exists()


def test_never_overwrites_an_existing_file(tmp_path: Path) -> None:
    out = tmp_path / "b.tar.gz"
    out.write_text("precious")
    with pytest.raises(RelayError, match="refusing to overwrite"):
        write_bundle(_staging(tmp_path), MANIFEST, out)
    assert out.read_text() == "precious"


def test_symlinks_are_not_packed(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("do not ship")
    (staging / "p" / "link.txt").symlink_to(secret)
    out = tmp_path / "b.tar.gz"
    write_bundle(staging, MANIFEST, out)
    with tarfile.open(out) as tar:
        assert "p/link.txt" not in tar.getnames()


@pytest.mark.parametrize("name", ["../escape.txt", "a/../../escape.txt"])
def test_rejects_path_traversal(tmp_path: Path, name: str) -> None:
    member = tarfile.TarInfo(name)
    member.size = 1
    with (
        pytest.raises(RelayError, match="unsafe"),
        open_bundle(_raw_bundle(tmp_path / "b", member)),
    ):
        pass
    assert not (tmp_path / "escape.txt").exists()


def test_rejects_links(tmp_path: Path) -> None:
    member = tarfile.TarInfo("link")
    member.type = tarfile.SYMTYPE
    member.linkname = "/etc/passwd"
    with pytest.raises(RelayError, match="links"), open_bundle(_raw_bundle(tmp_path / "b", member)):
        pass


def test_rejects_oversized_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bundle, "MAX_BUNDLE_BYTES", 10)
    member = tarfile.TarInfo("big")
    member.size = 11
    with (
        pytest.raises(RelayError, match="larger"),
        open_bundle(_raw_bundle(tmp_path / "b", member)),
    ):
        pass


@pytest.mark.parametrize(
    "manifest",
    [{"format_version": 99}, {**asdict(MANIFEST), "sessions": "s1"}],
)
def test_rejects_bad_manifest(tmp_path: Path, manifest: dict) -> None:
    with (
        pytest.raises(RelayError, match="manifest"),
        open_bundle(_raw_bundle(tmp_path / "b", manifest=manifest)),
    ):
        pass


@pytest.mark.parametrize("content", [None, b"not a tarball"])
def test_unreadable_bundle_is_a_clean_error(tmp_path: Path, content: bytes | None) -> None:
    path = tmp_path / "b.tar.gz"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(RelayError, match="cannot read bundle"), open_bundle(path):
        pass


def test_truncated_bundle_is_a_clean_error(tmp_path: Path) -> None:
    staging = _staging(tmp_path)
    (staging / "p" / "big.bin").write_bytes(bytes(range(256)) * 4096)
    out = tmp_path / "b.tar.gz"
    write_bundle(staging, MANIFEST, out)
    out.write_bytes(out.read_bytes()[: out.stat().st_size // 2])
    with pytest.raises(RelayError, match="cannot read bundle"), open_bundle(out):
        pass

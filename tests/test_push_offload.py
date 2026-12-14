"""push and offload, including compressed transfer and retention.

Fixtures live in conftest.py.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from conftest import run

from gwarchive import external, naming, tarball, tombstone


def test_keep_prunes_on_every_remote_it_recorded(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """--keep had only ever been exercised against a single remote."""
    stamps(["20260101-000001", "20260101-000002"])
    one, two = tmp_path / "r1", tmp_path / "r2"

    for _ in range(2):
        assert (
            run("push", "P1", "--remote", one, "--remote", two, "--keep", 1, "--path", archive).exit_code == 0
        )

    for remote in (one, two):
        assert [p.name for p in (remote / "Project").iterdir()] == [
            "P0001 Alpha [draft].20260101-000002.tar.gz"
        ]
    deleted = sorted(Path(c[1]).parent.parent.name for c in rclone_local if c[0] == "deletefile")
    assert deleted == ["r1", "r2"]
    versions = (tombstone.read_tombstone(sample) or {})["archive"]["versions"]  # type: ignore[index]
    assert len(versions) == 1


@pytest.mark.parametrize("command", ["pull", "restore"])
def test_pull_and_restore_json_shape(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    command: str,
) -> None:
    """Neither command's --json payload had ever been parsed by a test."""
    remote = tmp_path / "remote"
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0

    result = run(command, "P1", "--json", "--path", archive)
    assert result.exit_code == 0
    (entry,) = json.loads(result.stdout)
    assert entry["prefix"] == "P0001"
    assert entry["category"] == "Project"
    assert entry["dry_run"] is False
    assert entry["archive"].endswith(".tar.gz")
    assert ("restored" in entry) is (command == "restore")


def test_remote_resolution_cli_and_env(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GWARCHIVE_REMOTE", raising=False)
    run("create", "P", "Alpha", "--path", archive)

    # Missing remote exits 2
    res = run("push", "P1", "--no-compress", "--path", archive)
    assert res.exit_code == 2
    assert "No remote specified" in res.stderr

    # Env var works
    monkeypatch.setenv("GWARCHIVE_REMOTE", "nas:archive")
    calls = rclone()
    res = run("push", "P1", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert len(calls) == 1
    assert calls[0][2] == "nas:archive/Project/P0001 Alpha"

    # CLI option overrides env
    calls.clear()
    res = run("push", "P1", "--remote", "proton:backups", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert len(calls) == 1
    assert calls[0][2] == "proton:backups/Project/P0001 Alpha"


@pytest.mark.parametrize(
    "bad", ["unraid", "backup/nas", "~/backup", ".", " ", "backup/nas:", "./nas:", "~/nas:"]
)
def test_push_refuses_a_remote_without_a_colon(
    bad: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """rclone reads a colonless argument as a local directory; refuse before copying."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("push", "P1", "--remote", bad, "--no-compress", "--path", archive)
    assert res.exit_code == 2
    assert "not a remote target" in res.stderr
    assert calls == []
    assert tombstone.read_tombstone(archive / "Project" / "P0001 Alpha") is None

    dry = run("push", "P1", "--remote", bad, "--dry-run", "--path", archive)
    assert dry.exit_code == 2
    assert "Would push" not in dry.stdout


def test_push_refuses_a_colonless_remote_from_the_environment(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = rclone()
    monkeypatch.setenv("GWARCHIVE_REMOTE", "unraid")
    run("create", "P", "Alpha", "--path", archive)

    res = run("push", "P1", "--path", archive)
    assert res.exit_code == 2
    assert "not a remote target" in res.stderr
    assert "$GWARCHIVE_REMOTE" in res.stderr
    assert calls == []


def test_push_suggests_the_missing_colon(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("push", "P1", "--remote", "unraid", "--path", archive)
    assert "--remote unraid:" in res.stderr


def test_offload_refuses_a_colonless_remote_before_deleting_anything(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """The destructive command must fail on the remote, not after clearing the folder."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "notes.txt"
    doc.write_text("important data\n")

    res = run("offload", "P1", "--remote", "unraid", "--yes", "--path", archive)
    assert res.exit_code == 2
    assert "not a remote target" in res.stderr
    assert calls == []
    assert doc.exists()
    assert not tombstone.is_offloaded(archive / "Project" / "P0001 Alpha")


@pytest.mark.parametrize(
    "remote, expected",
    [
        ("nas:archive", "nas:archive/Project/P0001 Alpha"),
        ("nas:", "nas:Project/P0001 Alpha"),
        (":sftp,host=example.com:", ":sftp,host=example.com:Project/P0001 Alpha"),
        ("/Volumes/Backup", "/Volumes/Backup/Project/P0001 Alpha"),
    ],
)
def test_push_accepts_every_deliberate_remote_shape(
    remote: str,
    expected: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """A bare ``nas:``, a connection string and an absolute path are all real targets."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("push", "P1", "--remote", remote, "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert calls[0][2] == expected


def test_push_refuses_a_bad_remote_even_when_it_is_not_the_first(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """Every remote is checked before the first copy, so a good one is not half-pushed."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run(
        "push", "P1", "--remote", "nas:archive", "--remote", "unraid", "--no-compress", "--path", archive
    )
    assert res.exit_code == 2
    assert "not a remote target" in res.stderr
    assert calls == []


def test_push_drops_a_stray_recorded_remote_from_the_metadata(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """A push heals metadata a laxer version poisoned instead of carrying it forward."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    tombstone.write_tombstone(folder, {"prefix": "P0001", "remotes": ["unraid/Project/P0001 Alpha"]})

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 0
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert meta["remotes"] == ["nas:archive/Project/P0001 Alpha"]


def test_push_invokes_rclone_copy_and_writes_metadata(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "notes.txt"
    doc.write_text("important data\n")

    res = run("push", "P1", "--remote", "nas:archive", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert "Pushed" in res.stdout

    # Assert rclone was invoked with copy and --exclude
    assert len(calls) == 1
    folder_str = str(archive / "Project" / "P0001 Alpha")
    assert calls[0] == [
        "copy",
        folder_str,
        "nas:archive/Project/P0001 Alpha",
        "--create-empty-src-dirs",
        *external.RCLONE_EXCLUDES,
    ]

    # Local file is still there (push is non-destructive)
    assert doc.exists()

    # Metadata file is created
    meta = tombstone.read_tombstone(archive / "Project" / "P0001 Alpha")
    assert meta is not None
    assert meta["prefix"] == "P0001"
    assert meta["remotes"] == ["nas:archive/Project/P0001 Alpha"]
    assert "last_pushed_at" in meta
    assert "offloaded_at" not in meta  # not offloaded!
    assert not tombstone.is_offloaded(archive / "Project" / "P0001 Alpha")


def test_push_category_pushes_all_folders(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)

    res = run("push", "P", "--remote", "nas:archive", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert len(calls) == 2


def test_push_repeatable_remote(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("push", "P1", "--remote", "nas:archive", "--remote", "proton:mirror", "--path", archive)
    assert res.exit_code == 0
    assert len(calls) == 2
    meta = tombstone.read_tombstone(archive / "Project" / "P0001 Alpha")
    assert meta is not None
    assert meta["remotes"] == ["nas:archive/Project/P0001 Alpha", "proton:mirror/Project/P0001 Alpha"]


def test_push_skips_tombstones_and_preserves_their_metadata(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """Pushing an offloaded folder must not overwrite its recorded size/count with zeros."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "data.bin").write_bytes(b"x" * 1234)
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    before = tombstone.read_tombstone(folder)
    assert before is not None and before["size"] == 1234

    calls.clear()
    res = run("push", "P", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 0
    assert "Skipped" in res.stdout
    assert len(calls) == 0

    after = tombstone.read_tombstone(folder)
    assert after is not None
    assert after["size"] == 1234
    assert after["file_count"] == before["file_count"]
    assert "offloaded_at" in after


def test_offload_category_skips_already_offloaded_folders(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """A whole-category offload is re-runnable: parked folders are skipped, not fatal."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0002 Beta" / "doc.txt").write_text("beta")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)

    calls.clear()
    res = run("offload", "P", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert "Skipped" in res.stdout
    assert sum(call[0] == "copyto" for call in calls) == 1  # only Beta transferred
    assert tombstone.is_offloaded(archive / "Project" / "P0002 Beta")

    # And when everything is already parked, it succeeds with a clear message.
    calls.clear()
    res = run("offload", "P", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert "Nothing to offload" in res.stdout
    assert len(calls) == 0


def test_offload_prompts_and_declines_without_yes(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "data.bin"
    doc.write_bytes(b"12345")

    # User enters 'n'
    res = run("offload", "P1", "--remote", "nas:archive", "--path", archive, input="n\n")
    assert res.exit_code == 1
    assert "Offload cancelled" in res.stderr
    assert len(calls) == 0
    assert doc.exists()


def test_offload_deletes_local_contents_and_leaves_tombstone(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    doc = folder / "data.bin"
    doc.write_bytes(b"hello world")
    sub = folder / "P0001.01 Sub"
    sub.mkdir()
    (sub / "subfile.txt").write_text("sub")

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert "Offloaded" in res.stdout
    assert sum(call[0] == "copyto" for call in calls) == 1

    # Local contents deleted
    assert not doc.exists()
    assert not sub.exists()

    # Tombstone file remains
    assert (folder / naming.TOMBSTONE_NAME).exists()
    assert tombstone.is_offloaded(folder)
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert "offloaded_at" in meta
    assert meta["prefix"] == "P0001"


def test_offload_refuses_already_offloaded(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)

    # Second offload fails
    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "already offloaded" in res.stderr


def test_offload_dry_run_leaves_files_intact(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "doc.txt"
    doc.write_text("test")

    res = run("offload", "P1", "--remote", "nas:archive", "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "Would offload" in res.stdout
    assert len(calls) == 0
    assert doc.exists()
    assert not tombstone.is_offloaded(archive / "Project" / "P0001 Alpha")


def test_restore_downloads_and_clears_offloaded_status(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)
    assert tombstone.is_offloaded(folder)

    calls.clear()
    res = run("restore", "P1", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert "Restored" in res.stdout
    assert len(calls) == 1
    assert calls[0][1] == "nas:archive/Project/P0001 Alpha"

    # Status cleared
    assert not tombstone.is_offloaded(folder)
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert "offloaded_at" not in meta
    assert "restored_at" in meta


def test_list_marks_offloaded_folders(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)

    table_res = run("list", "P", "--path", archive)
    assert table_res.exit_code == 0
    assert "Status" in table_res.stdout
    assert "offloaded" in table_res.stdout

    json_res = run("list", "P", "--json", "--path", archive)
    assert json_res.exit_code == 0
    data = json.loads(json_res.stdout)
    p0001 = next(item for item in data if item["prefix"] == "P0001")
    p0002 = next(item for item in data if item["prefix"] == "P0002")
    assert p0001.get("offloaded") is True
    assert p0002.get("offloaded") is not True


def test_stats_excludes_tombstone_and_shows_offloaded(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "doc.txt"
    doc.write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)

    res = run("stats", "--path", archive)
    assert res.exit_code == 0
    assert "1 folder offloaded" in res.stdout
    assert "0 bytes" in res.stdout


def test_sync_rejects_subfolders(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    """Sync works on top-level folders only; a subfolder would flatten on the remote."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    sub = archive / "Project" / "P0001 Alpha" / "P0001.01 Notes"

    res = run("push", sub, "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 1
    assert "top-level" in res.stderr
    assert "gwarchive push P0001" in res.stderr


def test_sync_dot_selector_records_the_real_folder(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`push .` from inside a folder used the unresolved name, so the remote got ``.``."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "notes.txt").write_text("important data\n")

    monkeypatch.chdir(folder)
    res = run("push", ".", "--remote", "nas:archive", "--no-compress", "--path", archive)
    assert res.exit_code == 0

    assert calls[0] == [
        "copy",
        str(folder),
        "nas:archive/Project/P0001 Alpha",
        "--create-empty-src-dirs",
        *external.RCLONE_EXCLUDES,
    ]
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert meta["prefix"] == "P0001"


def test_offload_dry_run_on_already_offloaded_folder_reports_instead_of_dying(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)

    res = run("offload", "P1", "--remote", "nas:archive", "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "already offloaded" in res.stdout


def test_offload_writes_tombstone_before_deleting(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If deletion is interrupted, the folder must already read as offloaded."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")

    seen: list[bool] = []

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        seen.append(tombstone.is_offloaded(folder))
        real_unlink(self, missing_ok=missing_ok)

    real_unlink = Path.unlink
    monkeypatch.setattr(Path, "unlink", spy_unlink)

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    # Every deletion happened after the tombstone was already in place.
    assert seen and all(seen)


def test_multi_remote_offload_records_successful_copy_before_failure(
    archive: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the second remote fails, the first successful copy is still recorded."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    doc = folder / "doc.txt"
    doc.write_text("data")

    def _fake_run(args: Sequence[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
        rc = 1 if any("bad:" in arg for arg in args) else 0
        return subprocess.CompletedProcess(args=["rclone", *args], returncode=rc, stdout="", stderr="boom")

    monkeypatch.setattr(external, "run_rclone", _fake_run)

    res = run(
        "offload", "P1", "--remote", "good:archive", "--remote", "bad:archive", "--yes", "--path", archive
    )
    assert res.exit_code == 1
    # Local files preserved, not offloaded...
    assert doc.exists()
    assert not tombstone.is_offloaded(folder)
    # ...but the copy that did land is on record.
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert "good:archive/Project/P0001 Alpha" in tombstone.get_recorded_remotes(meta)


def test_restore_category_skips_live_folders(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")
    run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)

    calls.clear()
    res = run("restore", "P", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    # Only the offloaded folder was pulled; the live one was skipped.
    assert len(calls) == 1
    assert calls[0][1] == "nas:archive/Project/P0001 Alpha"
    assert "Skipped" in res.stdout and "Beta" in res.stdout


def test_rclone_failure_aborts_without_deleting_local_files(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    rclone(returncode=1, stderr="connection timed out")
    run("create", "P", "Alpha", "--path", archive)
    doc = archive / "Project" / "P0001 Alpha" / "keepme.txt"
    doc.write_text("don't delete me")

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)
    assert res.exit_code == 1
    assert "Could not offload" in res.stderr
    assert "connection timed out" in res.stderr
    # Crucial safety invariant: local file was not deleted!
    assert doc.exists()
    assert not tombstone.is_offloaded(archive / "Project" / "P0001 Alpha")


def test_push_uploads_one_object_per_remote(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The point of the whole feature: many files leave as a single object."""
    calls = rclone_local
    one, two = tmp_path / "r1", tmp_path / "r2"

    res = run("push", "P1", "--remote", one, "--remote", two, "--json", "--path", archive)
    assert res.exit_code == 0

    assert [call[0] for call in calls] == ["copyto", "copyto"]
    objects = sorted(p.name for p in (one / "Project").iterdir())
    assert len(objects) == 1
    assert objects[0].startswith("P0001 Alpha [draft].") and objects[0].endswith(".tar.gz")
    assert (two / "Project" / objects[0]).is_file()

    payload = json.loads(res.stdout)[0]
    arch = payload["archive"]
    assert arch["format"] == "tar.gz"
    assert arch["keep"] == 1
    assert len(arch["versions"]) == 1
    version = arch["versions"][0]
    assert version["name"] == objects[0]
    assert re.fullmatch(r"[0-9a-f]{64}", version["sha256"])
    assert version["member_count"] == 3  # notes.txt, sub/, sub/deep.bin -- and no cache
    assert version["compressed_size"] == (one / "Project" / objects[0]).stat().st_size


def test_archive_excludes_the_reserved_metadata_namespace(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The tombstone and .gwarchive-* never travel to a remote."""
    remote = tmp_path / "remote"

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0

    obj = next((remote / "Project").iterdir())
    with tarfile.open(obj, "r:gz") as tar:
        names = sorted(tar.getnames())
    assert names == ["notes.txt", "sub", "sub/deep.bin"]
    assert not any(n.startswith(".gwarchive-") for n in names)


def test_offload_then_restore_round_trips_the_contents(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The round trip that has to hold, byte for byte, through one object."""
    remote = tmp_path / "remote"
    folder = sample
    reference = tmp_path / "reference"
    shutil.copytree(folder, reference)

    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    assert tombstone.is_offloaded(folder)
    assert sorted(p.name for p in folder.iterdir()) == [".gwarchive-cache", naming.TOMBSTONE_NAME]

    assert run("restore", "P1", "--path", archive).exit_code == 0
    assert not tombstone.is_offloaded(folder)
    assert (folder / "notes.txt").read_text() == "top level\n"
    assert (folder / "sub" / "deep.bin").read_bytes() == (reference / "sub" / "deep.bin").read_bytes()
    # The excluded cache is local-only, so the round trip must leave it exactly
    # where it was -- never travelling is not a licence to delete it.
    assert (folder / ".gwarchive-cache" / "junk").exists()


def test_restore_refuses_an_object_that_fails_its_checksum(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """A corrupt object must leave an offloaded folder a clean tombstone."""
    remote = tmp_path / "remote"
    folder = sample
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0

    obj = next((remote / "Project").iterdir())
    with obj.open("ab") as handle:
        handle.write(b"corruption")

    res = run("restore", "P1", "--path", archive)
    assert res.exit_code == 1
    assert "checksum" in res.stderr
    # Only copy recorded, so the hint must not offer a --version 2 that is not there.
    assert "--version" not in res.stderr
    assert sorted(p.name for p in folder.iterdir()) == [".gwarchive-cache", naming.TOMBSTONE_NAME]
    assert tombstone.is_offloaded(folder)

    # With a spare copy retained, the same failure points at it.
    meta = tombstone.read_tombstone(folder) or {}
    versions = meta["archive"]["versions"]  # type: ignore[index]
    versions.append({**versions[0], "name": "P0001 Alpha [draft].20250101-000000.tar.gz"})
    tombstone.write_tombstone(folder, meta)
    res = run("restore", "P1", "--path", archive)
    assert res.exit_code == 1
    assert "--version 2" in res.stderr


def test_restore_warns_when_a_version_has_no_recorded_checksum(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """A hand-edited tombstone still restores, but says it could not verify."""
    remote = tmp_path / "remote"
    folder = sample
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0

    meta = tombstone.read_tombstone(folder) or {}
    meta["archive"]["versions"][0].pop("sha256")  # type: ignore[index]
    tombstone.write_tombstone(folder, meta)

    res = run("restore", "P1", "--path", archive)
    assert res.exit_code == 0
    assert "no recorded checksum" in res.stderr
    assert (folder / "notes.txt").read_text() == "top level\n"


def test_offload_keeps_what_the_archive_never_carried(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The rule that decides what is packed must decide what may be deleted.

    create_archive prunes the .gwarchive-* namespace by path component, but the
    delete loop skipped only the tombstone -- so a file under .gwarchive-cache/
    was excluded from the archive and then deleted locally, leaving no copy
    anywhere. verify_archive could not notice: expected and found both came
    from the same pruned walk.
    """
    remote = tmp_path / "remote"
    folder = sample
    (folder / ".gwarchive-cache" / "junk").write_text("the only copy")

    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    assert (folder / ".gwarchive-cache" / "junk").read_text() == "the only copy"
    # What *was* packed is gone, so the offload still did its job.
    assert not (folder / "notes.txt").exists()
    assert not (folder / "sub").exists()


def test_the_mirror_excludes_the_same_namespace_the_archive_does(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """--no-compress used to upload the .gwarchive-* namespace the tar filter drops."""
    calls = rclone_local
    remote = tmp_path / "remote"

    assert run("push", "P1", "--no-compress", "--remote", remote, "--path", archive).exit_code == 0
    assert calls[0][0] == "copy"
    assert calls[0][3] == "--create-empty-src-dirs"
    assert calls[0][4:] == external.RCLONE_EXCLUDES


def test_no_compress_copies_files_and_records_no_archive(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The escape hatch keeps the old per-file mirror, tombstone included."""
    calls = rclone_local
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--no-compress", "--path", archive).exit_code == 0
    assert calls[0][0] == "copy"
    assert (remote / "Project" / folder.name / "sub" / "deep.bin").is_file()
    assert "archive" not in (tombstone.read_tombstone(folder) or {})


def test_a_no_compress_push_clears_a_stale_archive_block(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """Leaving it would let restore fetch an object this push never refreshed."""
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    assert "archive" in (tombstone.read_tombstone(folder) or {})

    assert run("push", "P1", "--remote", remote, "--no-compress", "--path", archive).exit_code == 0
    assert "archive" not in (tombstone.read_tombstone(folder) or {})


def test_keep_retains_the_newest_copies_and_removes_the_rest(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """--keep 2 leaves two objects on the remote and two recorded versions."""
    calls = rclone_local
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"
    folder = sample

    for _ in range(3):
        assert run("push", "P1", "--remote", remote, "--keep", 2, "--path", archive).exit_code == 0

    objects = sorted(p.name for p in (remote / "Project").iterdir())
    assert objects == [
        "P0001 Alpha [draft].20260101-000002.tar.gz",
        "P0001 Alpha [draft].20260101-000003.tar.gz",
    ]
    versions = (tombstone.read_tombstone(folder) or {})["archive"]["versions"]  # type: ignore[index]
    assert [v["name"] for v in versions] == list(reversed(objects))

    deleted = [call[1] for call in calls if call[0] == "deletefile"]
    assert deleted == [str(remote / "Project" / "P0001 Alpha [draft].20260101-000001.tar.gz")]


def test_a_rename_between_pushes_does_not_invert_the_version_index(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Object names start with the folder name, so name order is not time order.

    prune_versions used to re-sort survivors by object name. One rename to a
    lexicographically earlier descriptor then put the *older* copy at index 0,
    so a default restore served stale content for good and the next prune
    deleted the second-newest object instead of the oldest.
    """
    calls = rclone_local
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"

    for _ in range(2):
        assert run("push", "P1", "--remote", remote, "--keep", 2, "--path", archive).exit_code == 0
    # "Aardvark" sorts before "Alpha", which is the whole point.
    assert run("rename", "P1", "Aardvark", "--path", archive).exit_code == 0
    assert run("push", "P1", "--remote", remote, "--keep", 2, "--path", archive).exit_code == 0

    folder = archive / "Project" / "P0001 Aardvark"
    versions = (tombstone.read_tombstone(folder) or {})["archive"]["versions"]  # type: ignore[index]
    assert [v["name"] for v in versions] == [
        "P0001 Aardvark.20260101-000003.tar.gz",
        "P0001 Alpha [draft].20260101-000002.tar.gz",
    ]
    # The oldest went, not the second-newest.
    deleted = [Path(call[1]).name for call in calls if call[0] == "deletefile"]
    assert deleted == ["P0001 Alpha [draft].20260101-000001.tar.gz"]
    # And the newest is what a bare restore reaches for.
    arch = (tombstone.read_tombstone(folder) or {})["archive"]
    assert tarball.select_version(arch, None, "P0001")["name"] == "P0001 Aardvark.20260101-000003.tar.gz"  # type: ignore[arg-type]


def test_prune_does_not_retry_a_delete_it_already_made(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Recorded remotes are a historical union; several can name one object.

    After a rename the tombstone lists both directory paths, and both map to
    the same sibling object -- so the second deletefile used to fail on the
    file the first had just removed, marking a successful prune as failed and
    keeping the entry for a retry that could never succeed.
    """
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    assert run("rename", "P1", "Beta", "--path", archive).exit_code == 0
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 0
    assert "Could not remove" not in res.stderr

    folder = archive / "Project" / "P0001 Beta"
    meta = tombstone.read_tombstone(folder) or {}
    assert len(meta["archive"]["versions"]) == 1  # type: ignore[index]
    assert "Removed 1 older copy" in res.stdout


def test_prune_never_touches_a_remote_this_push_did_not_write_to(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Finding C3: pruning used to run ``deletefile`` against every remote the
    tombstone had ever recorded, not just the ones the current push reached.

    Pushing the same folder to two *different* remotes in turn, with the
    default keep of 1, must not delete remA's object when remB's push prunes:
    remA never received this push's version, so it has nothing newer on it
    to justify deleting the old one, and an object a push never touched must
    come out of the run untouched.
    """
    stamps(["20260101-000001", "20260101-000002"])
    remote_a = tmp_path / "remA"
    remote_b = tmp_path / "remB"

    assert run("push", "P1", "--remote", remote_a, "--path", archive).exit_code == 0
    res = run("push", "P1", "--remote", remote_b, "--path", archive)
    assert res.exit_code == 0
    assert "Removed" not in res.stdout

    folder = archive / "Project" / "P0001 Alpha [draft]"
    meta = tombstone.read_tombstone(folder) or {}
    versions = meta["archive"]["versions"]  # type: ignore[index]
    assert len(versions) == 2
    assert list((remote_a / "Project").glob("*.tar.gz"))
    assert list((remote_b / "Project").glob("*.tar.gz"))


def test_keep_zero_never_removes_a_copy(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """0 means keep everything -- retention off, not retention of nothing."""
    calls = rclone_local
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"

    for _ in range(2):
        assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0

    assert len(list((remote / "Project").iterdir())) == 2
    assert not [call for call in calls if call[0] == "deletefile"]


def test_a_failed_prune_warns_and_keeps_the_entry_for_next_time(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Cleanup failing is a storage cost, not a reason to fail the transfer."""
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    # Remove the object behind rclone's back, so deletefile fails.
    (remote / "Project" / "P0001 Alpha [draft].20260101-000001.tar.gz").unlink()

    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 0
    assert "Could not remove" in res.stderr
    versions = (tombstone.read_tombstone(folder) or {})["archive"]["versions"]  # type: ignore[index]
    assert len(versions) == 2


def test_version_selects_an_older_copy_and_rejects_an_unknown_one(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Retention without a way to read it back would just be storage."""
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("second push\n")
    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0

    assert run("pull", "P1", "--version", 2, "--yes", "--path", archive).exit_code == 0
    assert (folder / "notes.txt").read_text() == "top level\n"

    assert run("pull", "P1", "--version", 1, "--yes", "--path", archive).exit_code == 0
    assert (folder / "notes.txt").read_text() == "second push\n"

    res = run("pull", "P1", "--version", 9, "--yes", "--path", archive)
    assert res.exit_code == 2
    assert "No such version" in res.stderr
    assert "20260101-000001" in res.stderr


def test_push_dry_run_creates_no_archive_and_calls_no_rclone(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """Dry-run names the codec it would really use and touches nothing."""
    calls = rclone_local
    remote = tmp_path / "remote"
    folder = sample

    res = run("push", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "Would push" in res.stdout
    assert "tar.gz" in res.stdout
    assert calls == []
    assert not remote.exists()
    assert not (folder / naming.TOMBSTONE_NAME).exists()


def test_offload_refuses_when_scratch_space_is_short(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The archive is staged before anything is deleted, so it needs the room."""
    calls = rclone_local
    folder = sample

    class NoRoom:
        free = 1

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: NoRoom())

    res = run("offload", "P1", "--remote", tmp_path / "remote", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "scratch space" in res.stderr
    assert calls == []
    assert (folder / "notes.txt").is_file()


def test_offload_dry_run_refuses_when_scratch_space_is_short(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run must not predict the success the real run refuses."""
    calls = rclone_local
    folder = sample

    class NoRoom:
        free = 1

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: NoRoom())

    res = run("offload", "P1", "--remote", tmp_path / "remote", "--dry-run", "--path", archive)
    assert res.exit_code == 1
    assert "scratch space" in res.stderr
    assert "Would offload" not in res.stdout
    assert calls == []
    assert (folder / "notes.txt").is_file()
    assert not (folder / naming.TOMBSTONE_NAME).exists()


def test_offload_reserves_a_tar_header_for_each_empty_file(
    archive: Path,
    tmp_path: Path,
    folder: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Payload bytes are not the whole cost: every member also carries a
    512-byte tar header, so a tree of empty files needs room the size sum
    cannot see. This passed with 100 bytes free and then died on ENOSPC.
    """
    (folder / "doc.txt").write_bytes(b"")
    for n in range(49):
        (folder / f"empty{n}").write_bytes(b"")

    class NoRoom:
        free = 100

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: NoRoom())

    res = run("offload", "P1", "--remote", tmp_path / "remote", "--dry-run", "--path", archive)
    assert res.exit_code == 1
    assert "Not enough scratch space" in res.stderr
    assert "Would offload" not in res.stdout
    assert (folder / "doc.txt").is_file()


def test_offload_aborts_before_deleting_when_the_archive_is_short(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A truncated archive must cost an error, never the local files."""
    calls = rclone_local
    folder = sample

    real_create = tarball.create_archive

    def short_count(source: Path, out: Path, codec: str) -> tuple[int, int]:
        members, total = real_create(source, out, codec)
        return members + 1, total

    monkeypatch.setattr(tarball, "create_archive", short_count)

    res = run("offload", "P1", "--remote", tmp_path / "remote", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "expected" in res.stderr
    assert calls == []
    assert (folder / "notes.txt").read_text() == "top level\n"
    assert not tombstone.is_offloaded(folder)


def test_pull_over_a_live_folder_warns_before_overwriting(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """Extraction rewrites every member, where rclone copy skipped unchanged ones.

    C5+H1: a bare warning used to let the overwrite through unconditionally;
    pulling over local files now needs a confirmation (``--yes`` here) first.
    """
    remote = tmp_path / "remote"
    folder = sample
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0

    (folder / "notes.txt").write_text("local edit\n")
    (folder / "untouched.txt").write_text("not in the archive\n")

    res = run("pull", "P1", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert (folder / "notes.txt").read_text() == "top level\n"
    assert (folder / "untouched.txt").read_text() == "not in the archive\n"


def test_pull_over_a_live_folder_without_yes_is_refused(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """C5+H1: pulling over local files must stop and ask, not warn and proceed."""
    remote = tmp_path / "remote"
    folder = sample
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("local edit\n")

    res = run("pull", "P1", "--path", archive, input="n\n")
    assert res.exit_code == 1
    assert (folder / "notes.txt").read_text() == "local edit\n"


def test_pull_over_a_live_folder_under_json_without_yes_is_refused(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """C5+H1: --json has no prompt to answer, so it must refuse outright."""
    remote = tmp_path / "remote"
    folder = sample
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("local edit\n")

    res = run("pull", "P1", "--json", "--path", archive)
    assert res.exit_code == 2
    assert (folder / "notes.txt").read_text() == "local edit\n"


def test_dry_run_counts_the_copy_the_real_push_would_remove(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Pruning happens after the new version is recorded, so the projection
    has to include it -- a dry-run that understates deletions is worse than
    silence."""
    calls = rclone_local
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    calls.clear()

    res = run("push", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "Would remove 1 older copy" in res.stdout
    assert calls == []

    # And the real run removes exactly what the dry-run promised.
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert "Removed 1 older copy" in res.stdout
    assert len(list((remote / "Project").iterdir())) == 1


def test_offload_prompt_states_the_scratch_it_needs(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The archive is staged before deletion, so its cost belongs in the prompt."""

    res = run("offload", "P1", "--remote", str(tmp_path / "remote"), "--path", archive, input="n\n")
    assert res.exit_code == 1
    assert "Offload cancelled" in res.stderr

    # Against the prompt the user actually saw. This used to call
    # offload_summary itself and assert on the result -- with a different
    # remote list than the run used -- so deleting the call from the command
    # would have left it green. The panel goes to stderr, which is why it is
    # not on stdout; the suite fixes COLUMNS=200, so wrapping is not a reason
    # to avoid reading it.
    assert "packs" in res.stderr and "one tar.gz object per folder" in res.stderr
    assert "needs" in res.stderr and "$TMPDIR" in res.stderr
    assert "frees" in res.stderr


# ---------------------------------------------------------------------------
# Finding C6 -- a corrupt tombstone must stop the run, not read as absent
# ---------------------------------------------------------------------------


def test_push_refuses_a_corrupt_tombstone(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    """Finding C6: a truncated tombstone used to read as "no tombstone", so a
    re-push replaced the version index with a fresh, empty one instead of
    stopping. ``require_tombstone`` must exit 2 with a fix hint instead.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")
    (folder / naming.TOMBSTONE_NAME).write_text('{"prefix": "P0001", "archive":')  # truncated

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 2
    assert naming.TOMBSTONE_NAME in res.stderr
    assert "verify" in res.stderr


def test_offload_refuses_a_non_utf8_tombstone(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    """Finding C6: a tombstone that is not valid UTF-8 raises UnicodeDecodeError,
    a ValueError subclass -- it must read as corrupt, not crash or vanish.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")
    (folder / naming.TOMBSTONE_NAME).write_bytes(b"\xff\xfe\x00\x01")

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 2
    assert naming.TOMBSTONE_NAME in res.stderr


def test_write_tombstone_leaves_no_temp_file_behind(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C6: the write is atomic -- a temp file in the same directory,
    fsynced, then renamed over the real name -- so nothing half-written is
    ever left for the next read to call corrupt.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")

    assert run("push", "P1", "--remote", "nas:archive", "--path", archive).exit_code == 0
    assert not list(folder.glob(".gwarchive-offload.tmp-*"))
    assert tombstone.read_tombstone(folder) is not None


def test_offload_refuses_a_single_empty_target(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    """Finding C6: offloading a folder with nothing to archive must refuse,
    even as a dry run -- a dry run must not predict a success the real run
    would also refuse.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "holds no files" in res.stderr

    res = run("offload", "P1", "--remote", "nas:archive", "--dry-run", "--path", archive)
    assert res.exit_code == 1
    assert "holds no files" in res.stderr


def test_offload_skips_an_empty_folder_in_a_category_sweep(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C6: a category sweep with one empty folder among several must
    skip the empty one and still offload the rest, rather than dying outright.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")

    res = run("offload", "P", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert "Skipped" in res.stdout and "Beta" in res.stdout
    assert tombstone.is_offloaded(archive / "Project" / "P0001 Alpha")
    assert not tombstone.is_offloaded(archive / "Project" / "P0002 Beta")
    assert sum(call[0] == "copyto" for call in calls) == 1


# ---------------------------------------------------------------------------
# Finding C5 + H1 -- offloaded-with-local-files, and restore --keep-local
# ---------------------------------------------------------------------------


def test_push_refuses_offloaded_folder_that_holds_local_files(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C5: a folder pulled and then edited -- or left with leftovers by
    an interrupted offload -- still carries ``offloaded_at``. push used to
    call this "already on the remote" and skip it, which is false: the remote
    does not have what is on disk. It must refuse instead.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": ["nas:archive/Project/P0001 Alpha"],
        },
    )

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 1
    assert "already on the remote" not in res.stderr
    assert "local file" in res.stderr
    assert "--keep-local" in res.stderr
    assert (folder / "doc.txt").exists()


def test_restore_keep_local_clears_status_without_fetching(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C5+H1: --keep-local resolves an offloaded-with-local-files
    folder by trusting what is already on disk, fetching nothing.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("local edit\n")
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": ["nas:archive/Project/P0001 Alpha"],
        },
    )

    res = run("restore", "P1", "--keep-local", "--path", archive)
    assert res.exit_code == 0
    assert not calls
    assert not tombstone.is_offloaded(folder)
    meta = tombstone.read_tombstone(folder)
    assert meta is not None
    assert "restored_at" in meta
    assert (folder / "doc.txt").read_text() == "local edit\n"


def test_restore_keep_local_refuses_when_not_offloaded(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding H1: a single named target that isn't offloaded has no status to
    clear, so --keep-local must die rather than silently no-op.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("data")

    res = run("restore", "P1", "--keep-local", "--path", archive)
    assert res.exit_code == 1
    assert "not offloaded" in res.stderr


def test_restore_keep_local_refuses_an_empty_folder(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding H1: --keep-local on an offloaded folder with no local files
    would mark it restored with nothing there -- refuse instead.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    tombstone.write_tombstone(folder, {"prefix": "P0001", "offloaded_at": "2026-01-01T00:00:00"})

    res = run("restore", "P1", "--keep-local", "--path", archive)
    assert res.exit_code == 1
    assert "holds no local files" in res.stderr


def test_keep_local_refuses_what_looks_like_offload_leftovers(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C5: fewer local files than were offloaded reads as the
    leftovers of an interrupted offload. Marking those live would let the
    next keep=1 push replace the complete archive with a partial one, so
    --keep-local needs --yes there, and push's hint must not suggest it.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("leftover")
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "file_count": 5,
            "remotes": ["nas:archive/Project/P0001 Alpha"],
        },
    )

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 1
    assert "--keep-local" not in res.stderr

    res = run("restore", "P1", "--keep-local", "--path", archive)
    assert res.exit_code == 1
    assert "5 were offloaded" in res.stderr
    assert tombstone.is_offloaded(folder)

    res = run("restore", "P1", "--keep-local", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert not tombstone.is_offloaded(folder)
    assert not calls


def test_keep_local_rejects_fetch_options(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    """Finding C5: --keep-local fetches nothing, so a --version or --remote
    alongside it would be reported as success while doing nothing.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    res = run("restore", "P1", "--keep-local", "--version", "2", "--path", archive)
    assert res.exit_code == 2


def test_write_tombstone_keeps_a_readable_mode(archive: Path) -> None:
    """Finding C6: the atomic write goes through mkstemp, which creates 0600.
    The tombstone must keep the mode a plain write gave it, or a shared
    archive's tombstones become unreadable to everyone else.
    """
    folder = archive / "Project"
    tombstone.write_tombstone(folder, {"prefix": "P0001"})
    assert (folder / naming.TOMBSTONE_NAME).stat().st_mode & 0o777 == 0o644
    (folder / naming.TOMBSTONE_NAME).chmod(0o640)
    tombstone.write_tombstone(folder, {"prefix": "P0001"})
    assert (folder / naming.TOMBSTONE_NAME).stat().st_mode & 0o777 == 0o640


def test_restore_prompts_once_for_a_whole_category_overwrite(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C5+H1: one confirmation covers the whole batch, not one per
    folder -- declining must not have let an earlier folder in the category
    be overwritten first.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    for name in ("P0001 Alpha", "P0002 Beta"):
        folder = archive / "Project" / name
        (folder / "doc.txt").write_text("local edit\n")
        tombstone.write_tombstone(
            folder,
            {
                "prefix": name[:5],
                "offloaded_at": "2026-01-01T00:00:00",
                "remotes": [f"nas:archive/Project/{name}"],
            },
        )

    res = run("restore", "P", "--path", archive, input="n\n")
    assert res.exit_code == 1
    # stderr, and `== 1`. It used to count stdout, where the prompt never
    # appears, so the assertion read `0 <= 1` -- satisfied by one prompt, by
    # ten, and by none at all. The name of this test is the one thing it did
    # not check.
    assert res.stderr.count("Proceed with restore?") == 1
    assert not calls


def test_pull_under_json_without_yes_reports_would_overwrite_local(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding C5+H1: a dry run must say what it would clobber, in --json too."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("local edit\n")

    res = run("pull", "P1", "--remote", "nas:archive", "--dry-run", "--json", "--path", archive)
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data[0]["would_overwrite_local"] is True


# ---------------------------------------------------------------------------
# Finding H5 -- the local delete must skip reserved paths at any depth
# ---------------------------------------------------------------------------


def test_offload_delete_skips_reserved_paths_nested_in_subfolders(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding H5: the old delete loop only checked top-level children, so a
    reserved name nested inside a real subfolder was swept away by
    ``shutil.rmtree`` on its parent. The walk must be bottom-up and check
    every path component, never ``rmtree`` a whole subtree at once.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    sub = folder / "sub"
    sub.mkdir()
    (sub / "doc.txt").write_text("data")
    (sub / ".gwarchive-nested").write_text("must survive")

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert not (sub / "doc.txt").exists()
    assert (sub / ".gwarchive-nested").exists()


# ---------------------------------------------------------------------------
# Finding H6 -- only a file the snapshot still recognizes is deleted
# ---------------------------------------------------------------------------


def test_offload_keeps_back_a_file_changed_after_the_snapshot(
    archive: Path,
    tmp_path: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding H6: a file edited or created after the snapshot was taken (but
    before the archive is uploaded) must not be deleted sight-unseen. It
    stays local, and the run warns about it instead of silently losing it.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("data")

    from gwarchive.commands import upload

    real_snapshot = upload.snapshot_manifest

    def spy_snapshot(target: Path) -> dict[str, tuple[int, int]]:
        manifest = real_snapshot(target)
        # Simulate a write landing after the snapshot but before delete.
        (target / "late.txt").write_text("arrived after the snapshot\n")
        return manifest

    monkeypatch.setattr(upload, "snapshot_manifest", spy_snapshot)

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert "changed or appeared" in res.stderr
    assert (folder / "late.txt").read_text() == "arrived after the snapshot\n"


def test_offload_keeps_back_a_file_edited_after_the_snapshot(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Presence in the manifest is not enough: a path the snapshot still knows
    but whose bytes changed since must survive, because the upload carried the
    newer bytes and deleting them would lose the only copy that has them.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    doc = folder / "doc.txt"
    doc.write_text("data\n")

    from gwarchive.commands import upload

    real_snapshot = upload.snapshot_manifest

    def spy_snapshot(target: Path) -> dict[str, tuple[int, int]]:
        manifest = real_snapshot(target)
        # Same path, different size and mtime, landing after the snapshot.
        (target / "doc.txt").write_text("edited after the snapshot\n")
        return manifest

    monkeypatch.setattr(upload, "snapshot_manifest", spy_snapshot)

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)
    assert res.exit_code == 0
    assert "changed or appeared" in res.stderr
    assert doc.read_text() == "edited after the snapshot\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root unlinks from a read-only directory")
def test_offload_reports_a_file_the_filesystem_refused_to_delete(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """A refused unlink used to raise out of the delete loop, long after the
    tombstone said offloaded: no message, no JSON, the batch abandoned. It is
    now a leftover -- the same thing a file edited mid-run becomes -- and the
    next folder still goes through.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    locked = folder / "sub"
    locked.mkdir()
    stuck = locked / "stuck.txt"
    stuck.write_text("stay put\n")
    locked.chmod(0o555)
    other = archive / "Project" / "P0002 Beta"
    (other / "doc.txt").write_text("beta\n")

    try:
        res = run("offload", "P", "--remote", "nas:archive", "--yes", "--json", "--path", archive)
    finally:
        locked.chmod(0o755)

    assert res.exit_code == 0
    assert res.exception is None or isinstance(res.exception, SystemExit)
    assert len(json.loads(res.stdout)) == 2
    assert "stuck.txt" in res.stderr
    assert stuck.exists()
    assert tombstone.is_offloaded(folder)
    # The folder after the failure was still offloaded and emptied.
    assert not (other / "doc.txt").exists()
    assert tombstone.is_offloaded(other)


# ---------------------------------------------------------------------------
# Finding H7 -- keep_default falls back to the recorded keep, not just 1
# ---------------------------------------------------------------------------


def test_keep_falls_back_to_the_recorded_value_not_the_hardcoded_default(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Finding H7: a folder pushed once with --keep 3 must keep using 3 on a
    later push that passes no --keep at all, not silently fall back to 1.
    """
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--keep", 3, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("second push\n")
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("third push\n")
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 0
    assert "Removed" not in res.stdout

    meta = tombstone.read_tombstone(folder) or {}
    assert len(meta["archive"]["versions"]) == 3  # type: ignore[index]
    assert meta["archive"]["keep"] == 3  # type: ignore[index]


def test_dry_run_keep_fallback_matches_the_real_run(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """Finding H7: a dry run must use the same recorded-keep fallback the real
    run would, or it predicts a prune count the real run would not make.
    """
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"
    folder = sample

    assert run("push", "P1", "--remote", remote, "--keep", 3, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("second push\n")
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    (folder / "notes.txt").write_text("third push\n")

    res = run("push", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "Would remove" not in res.stdout


# ---------------------------------------------------------------------------
# Finding H2 -- symlinks and special files cannot round-trip through the archive
# ---------------------------------------------------------------------------


def test_push_warns_but_proceeds_on_an_unsupported_member(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding H2: push does not delete local files, so a symlink it cannot
    archive is a warning, not a refusal -- the original is still right there.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "real.txt").write_text("data")
    (folder / "link.txt").symlink_to(folder / "real.txt")

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 0
    assert "won't round-trip" in res.stderr
    assert "link.txt" in res.stderr
    assert len(calls) == 1


def test_offload_refuses_a_folder_with_an_unsupported_member(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """Finding H2: offload deletes the originals, so a symlink that cannot
    round-trip through the archive must refuse before anything is staged or
    deleted -- including under --dry-run, which must not predict a success
    the real run would refuse.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "real.txt").write_text("data")
    (folder / "link.txt").symlink_to(folder / "real.txt")

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "link.txt" in res.stderr
    assert not calls
    assert (folder / "link.txt").exists()

    res = run("offload", "P1", "--remote", "nas:archive", "--dry-run", "--path", archive)
    assert res.exit_code == 1
    assert "link.txt" in res.stderr


# ---------------------------------------------------------------------------
# A prompt a --json run cannot answer
#
# `--json` owns stdout, so a confirmation under it is worse than it looks: the
# panel and the question go to stderr, stdout stays empty, and the caller
# parsing stdout gets a parse error after the run has already exited 1. The
# rule was reasoned out in `pull`/`restore` and again in `--force-git`, and
# missed in the one command that deletes local files.
# ---------------------------------------------------------------------------


def test_offload_json_without_yes_refuses_instead_of_prompting(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "data.bin").write_bytes(b"hello world")

    res = run("offload", "P1", "--remote", "nas:archive", "--json", "--path", archive)

    assert res.exit_code == 2
    assert res.stdout.strip() == ""  # nothing a consumer could choke on
    assert "cannot answer" in res.stderr
    assert "--json --yes" in res.stderr
    assert calls == []  # refused before any transfer
    assert (folder / "data.bin").exists()  # and before any delete


def test_offload_json_with_yes_still_works(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """The guard tightened around the unanswerable case, not around --json."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "data.bin").write_bytes(b"hello world")

    res = run("offload", "P1", "--remote", "nas:archive", "--json", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert json.loads(res.stdout)  # a document, not a prompt


def test_offload_json_dry_run_without_yes_refuses_like_the_real_run(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """A dry run must not predict success the real run refuses."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "data.bin").write_bytes(b"hello world")

    res = run("offload", "P1", "--remote", "nas:archive", "--json", "--dry-run", "--path", archive)
    assert res.exit_code == 2
    assert res.stdout.strip() == ""
    assert "cannot answer" in res.stderr
    assert calls == []
    assert (folder / "data.bin").exists()


# ---------------------------------------------------------------------------
# A second shell offloading a folder further down the batch
#
# Every tombstone was read once, before the prompt. When another shell
# offloaded a later folder in the meantime, that folder held nothing but its
# tombstone: this run packed a 0-member archive (verify passes 0 == 0) and
# rebuilt the version index from its stale copy, so the other shell's version
# vanished -- `restore` came back empty, and --keep 1 could delete the real
# copy on the remote.
# ---------------------------------------------------------------------------


def test_offload_rereads_a_tombstone_a_second_shell_rewrote_mid_batch(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The prompt is a long wait; what came before it is not still true after."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "doc.txt").write_text("alpha\n")
    beta = archive / "Project" / "P0002 Beta"
    (beta / "doc.txt").write_text("beta\n")

    from rich.text import Text

    from gwarchive.commands import upload

    real_confirm = upload.confirm_destructive
    theirs: list[dict[str, object]] = []
    fired: list[bool] = []

    def spy_confirm(summary: str | Text, prompt: str, *, yes: bool) -> bool:
        # Shell B, offloading P2 while A waits to start on P1. Marked first:
        # B's own offload calls through here too.
        if not fired:
            fired.append(True)
            assert run("offload", "P2", "--remote", "nas:other", "--yes", "--path", archive).exit_code == 0
            arch = (tombstone.read_tombstone(beta) or {})["archive"]
            theirs.extend(arch["versions"])  # type: ignore[index]
        return real_confirm(summary, prompt, yes=yes)

    monkeypatch.setattr(upload, "confirm_destructive", spy_confirm)

    res = run("offload", "P", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0

    ours = (tombstone.read_tombstone(beta) or {})["archive"]["versions"]  # type: ignore[index]
    assert ours == theirs
    assert theirs and all(int(str(v["member_count"])) > 0 for v in theirs)


# ---------------------------------------------------------------------------
# Second audit round -- a remote that is the archive destroys it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["push", "offload"])
def test_a_remote_at_or_inside_the_archive_is_refused_before_any_transfer(
    archive: Path, rclone: Callable[..., list[list[str]]], command: str
) -> None:
    """``--remote "$GWARCHIVE_BASE"`` makes the destination the folder itself.

    rclone then has nothing to do, exits 0, and offload deletes every local
    file believing it reached the remote.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    for remote in (str(archive), str(archive / "Project"), str(archive / "copy")):
        for extra in ([], ["--dry-run"]):
            res = run(command, "P1", "--no-compress", "--remote", remote, "--yes", *extra, "--path", archive)
            assert res.exit_code == 2
            assert "archive itself" in res.stderr
            assert "Nothing to do" not in res.stderr
    assert not calls
    assert (folder / "doc.txt").read_text() == "body\n"


def test_reusing_a_remote_moves_it_last_so_restore_reads_the_newest_copy(
    archive: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    """The recorded order is the fallback restore reads: last wins.

    Pushing to A then B, editing, then offloading to A left A first, so
    restore fetched B -- the copy that predates the edit.
    """
    first, second = tmp_path / "a", tmp_path / "b"
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("first\n")
    assert run("push", "P1", "--no-compress", "--remote", first, "--path", archive).exit_code == 0
    assert run("push", "P1", "--no-compress", "--remote", second, "--path", archive).exit_code == 0

    (folder / "doc.txt").write_text("second\n")
    assert run("offload", "P1", "--no-compress", "--remote", first, "--yes", "--path", archive).exit_code == 0
    remotes = (tombstone.read_tombstone(folder) or {})["remotes"]
    assert remotes == [
        f"{second}/Project/P0001 Alpha",
        f"{first}/Project/P0001 Alpha",
    ]

    assert run("restore", "P1", "--path", archive).exit_code == 0
    assert (folder / "doc.txt").read_text() == "second\n"


def test_push_leaves_the_tombstone_an_offload_rewrote_mid_upload(
    archive: Path, rclone: Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """push's tombstone was built from a copy read before the upload.

    An offload that finished in that window owned the folder and its version
    index; push then wrote its stale copy back, dropping offloaded_at. The
    next push found 0 files, recorded an empty archive over the real version,
    and --keep 1 pruned the only copy on the remote.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    real = external.run_rclone
    fired: list[bool] = []

    def _fake(args: Sequence[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
        if not fired:
            fired.append(True)
            assert (
                run(
                    "offload", "P1", "--no-compress", "--remote", "nas:other", "--yes", "--path", archive
                ).exit_code
                == 0
            )
        return real(args, capture_output=capture_output)

    monkeypatch.setattr(external, "run_rclone", _fake)

    res = run("push", "P1", "--no-compress", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 1
    assert "offloaded by another process" in res.stderr
    assert tombstone.is_offloaded(folder)
    assert not (folder / "doc.txt").exists()
    assert calls


def test_push_skips_a_folder_that_is_empty_but_records_a_version(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """0 local files is not an empty folder when the tombstone names a version.

    Reaching this state means the push that emptied it lost offloaded_at -- see
    the mid-upload test above. Recording an empty archive there destroys the
    version index, and --keep 1 then prunes the object itself.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    version = {"name": "P0001 Alpha.20260101-000001.tar.gz", "member_count": 2}
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "remotes": [f"nas:archive/Project/{folder.name}"],
            "archive": {"format": "tar.gz", "keep": 1, "versions": [version]},
        },
    )

    res = run("push", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 1
    assert "no local files" in res.stderr
    assert "restore" in res.stderr
    assert not calls
    meta = tombstone.read_tombstone(folder) or {}
    assert meta["archive"]["versions"] == [version]  # type: ignore[index]


def test_push_of_a_category_skips_that_folder_and_pushes_the_rest(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """In a batch it is a skip, like an already-offloaded folder: the refusal
    fired at the first such folder and backed up nothing after it."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    alpha = archive / "Project" / "P0001 Alpha"
    (archive / "Project" / "P0002 Beta" / "doc.txt").write_text("beta\n")
    tombstone.write_tombstone(
        alpha,
        {
            "prefix": "P0001",
            "remotes": [f"nas:archive/Project/{alpha.name}"],
            "archive": {"format": "tar.gz", "keep": 1, "versions": [{"name": "gone.tar.gz"}]},
        },
    )

    res = run("push", "P", "--no-compress", "--remote", "nas:archive", "--json", "--path", archive)
    assert res.exit_code == 0
    assert "P0001 Alpha" in res.stderr
    entries = json.loads(res.stdout)
    assert [e.get("skipped") for e in entries] == ["empty", None]
    assert len(calls) == 1
    assert calls[0][1].endswith("P0002 Beta")


def test_offload_leaves_the_tombstone_a_second_offload_wrote_mid_copy(
    archive: Path, rclone: Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same window as push: the copy runs for minutes on the copy read first."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    real = external.run_rclone
    fired: list[bool] = []

    def _fake(args: Sequence[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
        if not fired:
            fired.append(True)
            assert (
                run("offload", "P1", "--no-compress", "--remote", "nas:other", "--yes", "--path", archive)
            ).exit_code == 0
        return real(args, capture_output=capture_output)

    monkeypatch.setattr(external, "run_rclone", _fake)

    res = run("offload", "P1", "--no-compress", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "offloaded by another process" in res.stderr
    assert calls
    assert tombstone.is_offloaded(folder)
    assert not (folder / "doc.txt").exists()
    assert (tombstone.read_tombstone(folder) or {})["remotes"] == [f"nas:other/Project/{folder.name}"]


@pytest.mark.parametrize("command", ["push", "offload"])
def test_the_loose_copy_asks_rclone_for_empty_directories(
    archive: Path, rclone: Callable[..., list[list[str]]], command: str
) -> None:
    """A directory that holds no files is still archive content.

    Without the flag rclone's per-file mirror skips it, so a restore brought
    back a folder that had lost every empty directory the user made.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    (folder / "empty").mkdir()

    res = run(command, "P1", "--no-compress", "--remote", "nas:archive", "--yes", "--path", archive)
    assert res.exit_code == 0
    copy = next(c for c in calls if c[0] == "copy")
    assert "--create-empty-src-dirs" in copy
    assert copy[3:][-len(external.RCLONE_EXCLUDES) :] == external.RCLONE_EXCLUDES


def test_push_of_a_category_skips_offloaded_leftovers_and_pushes_the_rest(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """One folder needing a decision stopped the whole category.

    The refusal fired inside the loop, so nothing after the first
    offloaded-with-leftovers folder was backed up, and no JSON was printed.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    alpha = archive / "Project" / "P0001 Alpha"
    (alpha / "doc.txt").write_text("leftover\n")
    (archive / "Project" / "P0002 Beta" / "doc.txt").write_text("beta\n")
    tombstone.write_tombstone(
        alpha,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "file_count": 4,
            "remotes": [f"nas:archive/Project/{alpha.name}"],
        },
    )

    res = run("push", "P", "--no-compress", "--remote", "nas:archive", "--json", "--path", archive)
    assert res.exit_code == 1
    assert "P0001 Alpha: skipped -- offloaded" in res.stderr
    entries = json.loads(res.stdout)
    assert [e.get("skipped") for e in entries] == ["leftovers", None]
    assert entries[1]["folder"].endswith("P0002 Beta")
    assert [c[2] for c in calls] == ["nas:archive/Project/P0002 Beta"]
    assert (alpha / "doc.txt").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root unlinks from a read-only directory")
def test_offload_does_not_call_a_file_it_could_not_delete_unuploaded(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """The upload carried every one of those bytes; only the unlink failed.

    Reporting it as "changed or appeared after packing, unuploaded" points at
    the uploader and hides the actual cause, and leaves a script no way to
    tell the two leftovers apart.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    locked = folder / "sub"
    locked.mkdir()
    (locked / "stuck.txt").write_text("stay put\n")

    locked.chmod(0o555)
    try:
        res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--json", "--path", archive)
    finally:
        locked.chmod(0o755)

    assert res.exit_code == 0
    (entry,) = json.loads(res.stdout)
    assert entry["leftover"] == ["sub/stuck.txt"]
    assert "uploaded, but could not be deleted locally" in res.stderr
    assert "unuploaded" not in res.stderr


def test_the_printed_hint_quotes_a_selector_that_holds_a_space(
    archive: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """A hint is meant to be pasted back into a shell."""
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    quoted = shlex.quote(str(folder))

    push = run("push", str(folder), "--remote", "nas:archive", "--force-git", "--json", "--path", archive)
    assert push.exit_code == 2
    assert f"push {quoted}" in push.stderr

    offload = run("offload", str(folder), "--remote", "nas:archive", "--json", "--path", archive)
    assert offload.exit_code == 2
    assert f"offload {quoted}" in offload.stderr


# ---------------------------------------------------------------------------
# Third audit round -- the guards that only held for one spelling or one moment
# ---------------------------------------------------------------------------


def _case_insensitive(directory: Path) -> bool:
    """True when this filesystem folds case, so one directory has two spellings."""
    probe = directory / "case-probe"
    probe.write_text("")
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


@pytest.mark.parametrize("command", ["push", "offload"])
@pytest.mark.parametrize("form", ["path", ":local:"])
def test_a_remote_in_another_case_is_still_the_archive(
    archive: Path,
    tmp_path: Path,
    rclone: Callable[..., list[list[str]]],
    command: str,
    form: str,
) -> None:
    """The archive-as-remote guard compared Path.resolve() text.

    APFS is case-insensitive, so the archive has more than one spelling and
    resolve() hands back the spelling it was given. `offload P1 --remote
    <archive in lowercase> --no-compress` copied the folder onto itself, rclone
    exited 0, and every local file was deleted with no copy anywhere. The
    `:local:` connection-string form reached the same place because it does not
    start with a slash.
    """
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive filesystem: this path has only one spelling")
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    remote = str(archive).lower()
    if form == ":local:":
        remote = f":local:{remote}"

    res = run(command, "P1", "--no-compress", "--remote", remote, "--yes", "--path", archive)

    assert res.exit_code == 2
    assert "archive itself" in res.stderr
    assert calls == []
    assert (folder / "doc.txt").read_text() == "body\n"


@pytest.mark.parametrize("command", ["push", "offload"])
def test_a_relative_local_remote_names_the_archive_from_inside_it(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    command: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rclone resolves a relative `:local:` path against the process's cwd.

    The archive-as-remote guard only looked at `:local:` paths that start with
    a slash, so from inside the archive `--remote :local:.` built a
    destination that WAS the source folder: rclone exited 0 with nothing to
    copy and offload deleted every local file believing it had been uploaded.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    monkeypatch.chdir(folder)

    res = run(command, "P1", "--no-compress", "--remote", ":local:.", "--yes", "--path", archive)

    assert res.exit_code == 2
    assert "archive itself" in res.stderr
    assert calls == []
    assert (folder / "doc.txt").read_text() == "body\n"


@pytest.mark.parametrize("command", ["push", "offload"])
def test_a_dotdot_remote_through_a_missing_directory_is_still_the_archive(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    command: str,
) -> None:
    """The archive-as-remote walk checks existing ancestors only.

    rclone cleans `..` segments lexically before comparing source and
    destination, so a path through a directory that does not exist resolves
    to the archive itself while every exists() probe misses it. Offload then
    deleted every local file believing the copy had succeeded.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    remote = os.path.join(str(archive), "..", "nope", "..", archive.name)

    res = run(command, "P1", "--no-compress", "--remote", remote, "--yes", "--path", archive)

    assert res.exit_code == 2
    assert "archive itself" in res.stderr
    assert calls == []
    assert (folder / "doc.txt").read_text() == "body\n"


def test_compressed_offload_to_a_fresh_local_remote_succeeds(
    archive: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compressed objects land beside `dest`, so a fresh remote has no dir there.

    rclone lsf on that missing directory exits 3; that is not the source
    folder listing its tombstone, and must not fail the offload after upload.
    """
    calls = rclone_local
    fake = external.run_rclone

    def _fake(args: Sequence[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
        if args[0] == "lsf":
            calls.append(list(args))
            dest = Path(args[-1])
            if not dest.is_dir():
                return subprocess.CompletedProcess(
                    ["rclone", *args], 3, "", "2026/12/14 ERROR : error listing: directory not found"
                )
        return fake(args, capture_output=capture_output)

    monkeypatch.setattr(external, "run_rclone", _fake)
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    res = run("offload", "P1", "--remote", tmp_path / "fresh", "--yes", "--path", archive)

    assert res.exit_code == 0, res.stderr
    assert not (folder / "doc.txt").exists()
    assert tombstone.is_offloaded(folder)
    assert any(call[0] == "lsf" for call in calls)


@pytest.mark.skipif(shutil.which("rclone") is None, reason="no rclone on PATH; CI has none")
def test_a_real_compressed_offload_to_a_fresh_local_remote_succeeds(
    archive: Path, tmp_path: Path, gzip_codec: None
) -> None:
    """The same fresh-remote lsf exit 3 through the real binary."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    remote = tmp_path / "fresh"

    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)

    assert res.exit_code == 0, res.stderr
    assert not (folder / "doc.txt").exists()
    assert tombstone.is_offloaded(folder)
    assert list(remote.glob("Project/P0001 Alpha.*.tar.gz"))


def test_offload_refuses_a_destination_that_resolves_to_the_source(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alias or type=local remote gets past the path guard up front.

    After the copy, the destination itself is asked for its top-level files.
    The mirror excludes the tombstone, so a destination listing it is the
    source folder itself, and no local file may be deleted.
    """
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_TYPE", "alias")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_REMOTE", str(archive))
    calls: list[list[str]] = []

    def _fake(args: Sequence[str], *, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        stdout = ""
        if args[0] == "lsf":
            root = Path(os.environ["RCLONE_CONFIG_MYARC_REMOTE"])
            dest = root / args[-1].split(":", 1)[1]
            stdout = "".join(f"{path.name}\n" for path in sorted(dest.iterdir()) if path.is_file())
        return subprocess.CompletedProcess(["rclone", *args], 0, stdout, "")

    monkeypatch.setattr(external, "run_rclone", _fake)

    res = run("offload", "P1", "--no-compress", "--remote", "myarc:", "--yes", "--path", archive)

    assert res.exit_code != 0
    assert "not a separate destination" in res.stderr
    assert (folder / "doc.txt").read_text() == "body\n"
    assert not tombstone.is_offloaded(folder)
    lsf = [call for call in calls if call[0] == "lsf"]
    assert lsf == [["lsf", "--max-depth", "1", "--files-only", "myarc:Project/P0001 Alpha"]]


def test_a_compressed_offload_into_itself_names_the_stray_object(
    archive: Path, rclone: Callable[..., list[list[str]]], gzip_codec: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The object was copied beside the folder before the destination was
    found to be the folder itself; the hint has to say how to remove it."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_TYPE", "alias")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_REMOTE", str(archive))
    rclone()
    real = external.run_rclone

    def _lists_the_folder(
        args: Sequence[str], *, capture_output: bool = False
    ) -> subprocess.CompletedProcess[str]:
        if args[0] == "lsf":
            return subprocess.CompletedProcess(
                ["rclone", *args], 0, f"{naming.TOMBSTONE_NAME}\ndoc.txt\n", ""
            )
        return real(args, capture_output=capture_output)

    monkeypatch.setattr(external, "run_rclone", _lists_the_folder)

    res = run("offload", "P1", "--remote", "myarc:", "--yes", "--path", archive)

    assert res.exit_code != 0
    assert "rclone deletefile 'myarc:Project/P0001 Alpha." in res.stderr
    assert (folder / "doc.txt").read_text() == "body\n"


@pytest.mark.skipif(shutil.which("rclone") is None, reason="no rclone on PATH; CI has none")
def test_offload_refuses_a_real_alias_remote_pointing_at_the_archive(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same alias spelling through the real binary's path resolution."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_TYPE", "alias")
    monkeypatch.setenv("RCLONE_CONFIG_MYARC_REMOTE", str(archive))

    res = run("offload", "P1", "--no-compress", "--remote", "myarc:", "--yes", "--path", archive)

    assert res.exit_code != 0
    assert "not a separate destination" in res.stderr
    assert (folder / "doc.txt").read_text() == "body\n"
    assert not tombstone.is_offloaded(folder)


def test_a_symlink_made_during_the_git_step_is_not_deleted(
    archive: Path,
    rclone: Callable[..., list[list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rclone skips a symlink; the pre-delete snapshot must not record one.

    The unsupported-member check runs before the git step, which can take
    minutes and create a link of its own. The snapshot then lstat'd it, the
    `--no-compress` copy had skipped it, and the delete removed the only copy
    of what never travelled.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    from gwarchive.commands import upload

    real_git_step = upload.git_step

    def git_step_then_link(
        run_state: object, target: Path, meta: dict[str, object], *, as_json: bool
    ) -> dict[str, object] | None:
        (target / "late-link").symlink_to(target / "doc.txt")
        return real_git_step(run_state, target, meta, as_json=as_json)  # type: ignore[arg-type]

    monkeypatch.setattr(upload, "git_step", git_step_then_link)

    res = run("offload", "P1", "--remote", "nas:archive", "--yes", "--no-compress", "--path", archive)

    assert res.exit_code == 0
    assert "changed or appeared" in res.stderr
    assert (folder / "late-link").is_symlink(), "a symlink the copy skipped was deleted"


def test_push_leaves_the_tombstone_an_offload_rewrote_during_the_git_step(
    archive: Path, rclone: Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """push writes a second tombstone when the git step records something.

    That write was built from the copy read before the git step, which runs
    for minutes: an offload finishing in that window had its offloaded_at and
    version index overwritten, and the push then reported a folder it never
    copied as pushed.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")

    from gwarchive.commands import upload

    real_git_step = upload.git_step
    record: dict[str, object] = {"repos": [{"name": folder.name}]}
    fired: list[bool] = []

    def git_step_then_offload(
        run_state: object, target: Path, meta: dict[str, object], *, as_json: bool
    ) -> dict[str, object] | None:
        if not fired:
            fired.append(True)
            second = run(
                "offload", "P1", "--no-compress", "--remote", "nas:other", "--yes", "--path", archive
            )
            assert second.exit_code == 0
            return record
        return real_git_step(run_state, target, meta, as_json=as_json)  # type: ignore[arg-type]

    monkeypatch.setattr(upload, "git_step", git_step_then_offload)

    res = run("push", "P1", "--no-compress", "--remote", "nas:archive", "--path", archive)

    assert res.exit_code == 1
    assert "offloaded by another process" in res.stderr
    assert tombstone.is_offloaded(folder)
    assert not (folder / "doc.txt").exists()
    assert (tombstone.read_tombstone(folder) or {})["remotes"] == [f"nas:other/Project/{folder.name}"]


def test_rclone_is_told_not_to_print_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """$RCLONE_PROGRESS=true makes rclone print its progress block to stdout.

    stdout is the --json document and the dry-run report; a flag beats the
    environment variable, so every invocation carries it.
    """
    seen: list[list[str]] = []

    def _fake_subprocess_run(cmd: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)

    external.run_rclone(["lsd", "nas:"])

    assert seen == [["rclone", "--progress=false", "--dry-run=false", "lsd", "nas:"]]


def test_rclone_inherits_no_environment_that_can_skip_or_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """$RCLONE_DRY_RUN=true or a filter/skip variable turns copy into a no-op.

    rclone exits 0 either way, so offload deletes files that never uploaded.
    The fixed argv disables dry-run and drops the settings that can omit files.
    """
    seen: list[tuple[list[str], dict[str, object]]] = []

    def _fake_subprocess_run(cmd: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    dangerous = {
        "RCLONE_DRY_RUN": "true",
        "RCLONE_INCLUDE": "*.txt",
        "RCLONE_INCLUDE_FROM": "/tmp/inc",
        "RCLONE_EXCLUDE": "*.txt",
        "RCLONE_EXCLUDE_FROM": "/tmp/exc",
        "RCLONE_EXCLUDE_IF_PRESENT": ".ignore",
        "RCLONE_FILTER": "- *.txt",
        "RCLONE_FILTER_FROM": "/tmp/filt",
        "RCLONE_FILES_FROM": "/tmp/files",
        "RCLONE_FILES_FROM_RAW": "/tmp/files-raw",
        "RCLONE_FILES_FROM0": "/tmp/files0",
        "RCLONE_MIN_AGE": "1y",
        "RCLONE_MIN_SIZE": "1G",
        "RCLONE_MAX_AGE": "1y",
        "RCLONE_MAX_SIZE": "1K",
        "RCLONE_MAX_DEPTH": "1",
        "RCLONE_IGNORE_EXISTING": "true",
        "RCLONE_UPDATE": "true",
        "RCLONE_SIZE_ONLY": "true",
        "RCLONE_COMPARE_DEST": "/tmp/already",
        "RCLONE_LOCAL_ONE_FILE_SYSTEM": "true",
    }
    for name, value in dangerous.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("RCLONE_CONFIG_NAS_TYPE", "local")

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)

    external.run_rclone(["copy", "/src", "nas:dst"])

    ((cmd, kwargs),) = seen
    assert cmd == ["rclone", "--progress=false", "--dry-run=false", "copy", "/src", "nas:dst"]
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert not dangerous.keys() & env.keys()
    assert env["RCLONE_CONFIG_NAS_TYPE"] == "local"


def test_git_output_that_is_not_utf8_does_not_crash_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config value holding a byte that is not UTF-8.

    _run_bounded decoded git's output strictly, so UnicodeDecodeError came out
    of communicate() and every command that discovered repositories crashed
    rather than reading the rest of the config.
    """
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    with (repo / ".git" / "config").open("ab") as handle:
        handle.write(b"[user]\n\tname = x\xffy\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    proc = external.run_git(["config", "--list"], cwd=repo)

    assert proc.returncode == 0
    assert "user.name=x" in proc.stdout
    assert "\udcff" in proc.stdout


def test_offload_rechecks_for_unsupported_members_after_the_prompt(
    archive: Path, rclone: Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlink made while the confirmation waits is skipped by rclone under
    --no-compress and then deleted along with everything else.

    The check ran only before the prompt, which is the longest wait in the
    command.
    """
    rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "real.txt").write_text("data\n")

    from rich.text import Text

    from gwarchive.commands import upload

    real_confirm = upload.confirm_destructive

    def confirm_then_link(summary: str | Text, prompt: str, *, yes: bool) -> bool:
        (folder / "late.txt").symlink_to(folder / "real.txt")
        return real_confirm(summary, prompt, yes=yes)

    monkeypatch.setattr(upload, "confirm_destructive", confirm_then_link)

    res = run("offload", "P1", "--no-compress", "--remote", "nas:archive", "--yes", "--path", archive)

    assert res.exit_code == 1
    assert "late.txt" in res.stderr
    assert (folder / "late.txt").is_symlink()
    assert (folder / "real.txt").read_text() == "data\n"
    assert not tombstone.is_offloaded(folder)


def test_offload_json_reports_a_symlink_found_after_the_prompt_as_skipped(
    archive: Path, rclone: Callable[..., list[list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skipped folder still needs a result and a failing exit under --json."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "real.txt").write_text("data\n")

    from rich.text import Text

    from gwarchive.commands import upload

    real_confirm = upload.confirm_destructive

    def confirm_then_link(summary: str | Text, prompt: str, *, yes: bool) -> bool:
        (folder / "late.txt").symlink_to(folder / "real.txt")
        return real_confirm(summary, prompt, yes=yes)

    monkeypatch.setattr(upload, "confirm_destructive", confirm_then_link)

    res = run(
        "offload", "P1", "--no-compress", "--remote", "nas:archive", "--yes", "--json", "--path", archive
    )

    assert res.exit_code == 1
    (entry,) = json.loads(res.stdout)
    assert entry["folder"].endswith("P0001 Alpha")
    assert entry["skipped"] == "unsupported"
    assert entry["offloaded"] is False
    assert entry["remotes"] == []
    assert set(entry) == {
        "folder",
        "prefix",
        "category",
        "size",
        "file_count",
        "remotes",
        "archive",
        "pruned",
        "leftover",
        "offloaded",
        "git",
        "dry_run",
        "skipped",
    }
    assert calls == []
    assert (folder / "late.txt").is_symlink()
    assert not tombstone.is_offloaded(folder)

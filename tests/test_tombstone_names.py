"""A recorded object name is a filename, not a path.

`.gwarchive-offload.json` lives inside the folder, so anything that can write
to the folder can write the tombstone -- which `g agent` makes routine, since
a launched agent has exactly that access. The recorded name is then used to
build both a remote path and a local staging path, and `Path(tmp) / name`
with an absolute name discards `tmp` entirely.

These tests tamper with a REAL tombstone produced by a real push, rather than
hand-writing one, so they keep testing the shape the tool actually emits.
"""

import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from conftest import run

from gwarchive.naming import TOMBSTONE_NAME


def push_then_tamper(archive: Path, folder: Path, remote: Path, name: str) -> None:
    """Push for real, then rewrite the recorded object name."""
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    meta = json.loads((folder / TOMBSTONE_NAME).read_text())
    meta["archive"]["versions"][0]["name"] = name
    (folder / TOMBSTONE_NAME).write_text(json.dumps(meta, indent=2))


def test_an_absolute_recorded_name_cannot_overwrite_a_file(
    archive: Path,
    folder: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The whole chain, as something with write access to the folder would do it.

    `Path(tmp) / "/abs/path"` is "/abs/path", so the staging destination lands
    wherever the name says. The source is a sibling of the recorded remote
    directory, which the tombstone also names -- so pointing that at a path
    inside the folder makes the copy read an attacker-supplied payload and
    write it over any file the user can write.
    """
    victim = tmp_path / "victim.txt"
    victim.write_text("original\n")

    # 1. the payload, planted where remote_archive_object will look for it:
    #    `<recorded dir>/..` joined with the absolute name.
    planted = folder / "stash" / str(victim).lstrip("/")
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text("payload\n")

    # 2. the tombstone: recorded remote inside the folder, name absolute.
    assert run("push", "P1", "--remote", tmp_path / "remote", "--path", archive).exit_code == 0
    meta = json.loads((folder / TOMBSTONE_NAME).read_text())
    inside = str(folder / "stash" / "x")
    meta["remotes"] = [inside]
    meta["archive"]["versions"][0]["remotes"] = [inside]
    meta["archive"]["versions"][0]["name"] = str(victim)
    (folder / TOMBSTONE_NAME).write_text(json.dumps(meta, indent=2))

    # 3. the hint `g agent` prints for an offloaded folder.
    result = run("pull", "P1", "-y", "--path", archive)

    assert victim.read_text() == "original\n", "a tombstone overwrote a file outside the archive"
    assert result.exit_code == 2


def test_a_traversing_recorded_name_is_refused(
    archive: Path,
    folder: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """`..` segments escape through the sibling-path join that builds the remote target."""
    push_then_tamper(archive, folder, tmp_path / "remote", "../../../../escaped.tar.gz")
    assert run("pull", "P1", "--remote", tmp_path / "remote", "-y", "--path", archive).exit_code == 2
    assert not (tmp_path / "escaped.tar.gz").exists()


@pytest.mark.parametrize("name", ["sub/dir.tar.gz", "", ".", ".."])
def test_only_a_plain_filename_is_accepted(
    archive: Path,
    folder: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    name: str,
) -> None:
    push_then_tamper(archive, folder, tmp_path / "remote", name)
    assert run("pull", "P1", "--remote", tmp_path / "remote", "-y", "--path", archive).exit_code == 2


def test_prune_cannot_delete_outside_the_remote(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    stamps: Callable[[Sequence[str]], None],
) -> None:
    """The same name reaches `rclone deletefile` when --keep prunes an old version.

    Worse than the staging write in kind: that one overwrites, this one deletes.
    """
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"
    victim = tmp_path / "keep-me.txt"
    victim.write_text("do not delete\n")

    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    meta = json.loads((sample / TOMBSTONE_NAME).read_text())
    meta["archive"]["versions"][0]["name"] = str(victim)
    (sample / TOMBSTONE_NAME).write_text(json.dumps(meta, indent=2))

    run("push", "P1", "--remote", remote, "--keep", 1, "--path", archive)
    assert victim.exists(), "prune deleted a file outside the remote"


def test_a_normal_round_trip_still_works(
    archive: Path,
    folder: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """The guard must not refuse the names the tool itself writes."""
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    (folder / "doc.txt").unlink()
    assert run("pull", "P1", "--remote", remote, "-y", "--path", archive).exit_code == 0
    assert (folder / "doc.txt").read_text() == "body\n"

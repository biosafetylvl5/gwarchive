"""`.access.toml` survives a push and a pull; `.gwarchive-*` still does not.

This pins the naming decision in PLAN-AGENT.md §3. The folder config is
deliberately NOT in the `.gwarchive-*` namespace, because members of that
namespace are stripped by three independent mechanisms -- RCLONE_EXCLUDES,
the tar member filter, and the staging walk -- and a config that describes how
to work on a project should travel with the project.

That behaviour is invisible until somebody pulls a folder on another machine,
which is exactly why it is worth a test: nothing else here would notice if a
future change to the exclude list swept the file up.
"""

import tarfile
from fnmatch import fnmatch
from pathlib import Path

import pytest
from conftest import run


@pytest.fixture
def configured(archive: Path) -> Path:
    """A folder carrying both a travelling config and a local-only one."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    (folder / ".access.toml").write_text('profile = "plain"\nshare = ["P0002"]\n')
    (folder / ".gwarchive-cache").mkdir()
    (folder / ".gwarchive-cache" / "junk").write_text("never travels\n")
    return folder


def test_the_compressed_path_carries_the_config(
    archive: Path, tmp_path: Path, configured: Path, rclone_local: list[list[str]], gzip_codec: None
) -> None:
    """The tar member filter prunes `.gwarchive-*`. `.access.toml` must not be caught by it."""
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0

    objects = list((remote / "Project").iterdir())
    assert len(objects) == 1, objects
    with tarfile.open(objects[0], "r:gz") as tar:
        members = tar.getnames()

    assert any(name.endswith(".access.toml") for name in members), members
    assert not any(".gwarchive-" in name for name in members), members


def test_the_loose_file_path_carries_the_config(
    archive: Path, tmp_path: Path, configured: Path, rclone_local: list[list[str]]
) -> None:
    """RCLONE_EXCLUDES drops `.gwarchive-*`. `.access.toml` is outside that namespace.

    Asserted against the patterns actually handed to rclone, not against the
    files the stand-in produced. The `rclone_local` fixture reimplements the
    copy and ignores `--exclude` entirely, so a version of this test that
    looked at the copied tree passed happily with the exclude list widened to
    `.*` -- it was measuring the fixture, not the contract.
    """
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--no-compress", "--path", archive).exit_code == 0

    call = next(c for c in rclone_local if c and c[0] == "copy")
    patterns = [value for flag, value in zip(call, call[1:], strict=False) if flag == "--exclude"]
    assert patterns, call

    assert not any(fnmatch(".access.toml", pattern) for pattern in patterns), patterns
    assert any(fnmatch(".gwarchive-cache", pattern) for pattern in patterns), patterns
    assert any(fnmatch(".gwarchive-offload.json", pattern) for pattern in patterns), patterns


def test_a_pulled_folder_arrives_ready_to_work(
    archive: Path, tmp_path: Path, configured: Path, rclone_local: list[list[str]], gzip_codec: None
) -> None:
    """The whole point of letting it travel: pull somewhere else and the config is there.

    Stands in for the second machine -- the config is removed locally after the
    push, so what comes back came from the remote rather than from disk.
    """
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0

    (configured / ".access.toml").unlink()
    assert not (configured / ".access.toml").exists()

    assert run("pull", "P1", "--remote", remote, "-y", "--path", archive).exit_code == 0
    assert (configured / ".access.toml").read_text() == 'profile = "plain"\nshare = ["P0002"]\n'

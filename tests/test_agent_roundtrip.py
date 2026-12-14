"""`.access.toml` survives a push and a pull; `.gwarchive-*` still does not.

The folder config is deliberately NOT in the `.gwarchive-*` namespace: that
namespace is dropped by RCLONE_EXCLUDES on the loose-file path and by the tar
member filter on the compressed path, refused again on extraction, and skipped
by offload's snapshot and delete walks. A config that describes how to work on
a project should travel with the project.

That behaviour is invisible until somebody pulls a folder on another machine,
which is exactly why it is worth a test: nothing else here would notice if a
future change to the exclude list swept the file up.
"""

import re
import shutil
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path

import pytest
from conftest import run

from gwarchive import external


def excluded(patterns: Sequence[str], path: str) -> bool:
    """rclone's glob rules: `*` stops at `/`, `**` crosses it, an unanchored pattern matches a tail.

    `fnmatch` says yes to `.gwarchive-cache/junk` for `.gwarchive-*`; rclone
    does not, and that difference is what put junk on a real remote. The
    case-insensitivity is rclone's `--ignore-case`, which RCLONE_EXCLUDES
    carries -- without it `.GWARCHIVE-offload.json` is a name APFS resolves to
    the real tombstone but the filter lets through.

    shortcut: `?` stays a literal here; no entry in RCLONE_EXCLUDES uses it.
    """
    tails = [path, *(path[index + 1 :] for index, char in enumerate(path) if char == "/")]
    for pattern in patterns:
        body = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        reaches = [path] if pattern.startswith("/") else tails
        if any(re.fullmatch(body, tail, re.IGNORECASE) for tail in reaches):
            return True
    return False


@pytest.fixture
def configured(archive: Path) -> Path:
    """A folder carrying both a travelling config and a local-only one."""
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "doc.txt").write_text("body\n")
    (folder / ".access.toml").write_text('profile = "plain"\nshare = ["P0002"]\n')
    (folder / ".gwarchive-cache").mkdir()
    (folder / ".gwarchive-cache" / "junk").write_text("never travels\n")
    # Upper case, and a different name so APFS does not resolve it to the
    # directory above: the same file the tar filter must still refuse.
    (folder / ".GWARCHIVE-Other").mkdir()
    (folder / ".GWARCHIVE-Other" / "junk").write_text("never travels\n")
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
    assert not any(".gwarchive-" in name.lower() for name in members), members


def test_the_loose_file_path_carries_the_config(
    archive: Path, tmp_path: Path, configured: Path, rclone_local: list[list[str]]
) -> None:
    """RCLONE_EXCLUDES drops `.gwarchive-*`. `.access.toml` is outside that namespace.

    Asserted against the patterns actually handed to rclone, not against the
    files the stand-in produced. The `rclone_local` fixture reimplements the
    copy and ignores `--exclude` entirely, so a version of this test that
    looked at the copied tree passed happily with the exclude list widened to
    `.*` -- it was measuring the fixture, not the contract.

    The patterns are matched with rclone's own rule, not `fnmatch`: `*` stops at
    a `/`, so `.gwarchive-*` alone excluded a file of that name but uploaded the
    contents of `.gwarchive-cache/` -- and the old `fnmatch` assertion called
    that a pass, because its `*` crosses `/`.
    """
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--no-compress", "--path", archive).exit_code == 0

    call = next(c for c in rclone_local if c and c[0] == "copy")
    patterns = [value for flag, value in zip(call, call[1:], strict=False) if flag == "--exclude"]
    assert patterns, call
    assert "--ignore-case" in call, call

    assert not excluded(patterns, ".access.toml"), patterns
    assert not excluded(patterns, "doc.txt"), patterns
    assert excluded(patterns, ".gwarchive-offload.json"), patterns
    assert excluded(patterns, ".gwarchive-cache"), patterns
    assert excluded(patterns, ".gwarchive-cache/junk"), patterns
    assert excluded(patterns, "sub/.gwarchive-x/y"), patterns
    assert excluded(patterns, ".GWARCHIVE-offload.json"), patterns
    assert excluded(patterns, ".GWARCHIVE-cache/junk"), patterns


@pytest.mark.skipif(shutil.which("rclone") is None, reason="no rclone on PATH; CI has none")
def test_real_rclone_drops_the_whole_namespace(tmp_path: Path) -> None:
    """The same patterns, through the real binary, against a real directory tree.

    The pure check above carries the regression; this is the cross-check that
    our reading of rclone's glob rule is the binary's behaviour.
    """
    source = tmp_path / "source"
    (source / ".gwarchive-cache").mkdir(parents=True)
    (source / "sub" / ".gwarchive-x").mkdir(parents=True)
    (source / ".GWARCHIVE-Other").mkdir()
    for name, body in {
        "doc.txt": "body\n",
        ".access.toml": 'profile = "plain"\n',
        ".gwarchive-cache/junk": "never travels\n",
        ".gwarchive-offload.json": "{}\n",
        "sub/.gwarchive-x/y": "never travels\n",
        # Upper case, and a distinct name because APFS folds case: the same
        # reserved namespace the tar filter already drops.
        ".GWARCHIVE-Other/z": "never travels\n",
    }.items():
        (source / name).write_text(body)

    destination = tmp_path / "destination"
    result = subprocess.run(
        ["rclone", "copy", str(source), str(destination), *external.RCLONE_EXCLUDES],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    copied = sorted(str(path.relative_to(destination)) for path in destination.rglob("*") if path.is_file())
    assert copied == [".access.toml", "doc.txt"]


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

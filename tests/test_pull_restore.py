"""pull and restore -- the two wrappers over one fetch_folders body.

Fixtures live in conftest.py.
"""

import contextlib
import io
import os
import tarfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from conftest import run

from gwarchive import naming, sync, tombstone


@pytest.mark.parametrize("command", ["pull", "restore"])
def test_pull_and_restore_refuse_a_colonless_remote(
    command: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run(command, "P1", "--remote", "unraid", "--path", archive)
    assert res.exit_code == 2
    assert calls == []


@pytest.mark.parametrize("command", ["pull", "restore"])
def test_pull_and_restore_refuse_a_colonless_remote_recorded_in_metadata(
    command: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """Metadata written by a laxer version points at a stray local copy, not a remote."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    tombstone.write_tombstone(
        folder,
        {"prefix": "P0001", "offloaded_at": "2026-01-01T00:00:00", "remotes": ["unraid/Project/P0001 Alpha"]},
    )

    res = run(command, "P1", "--path", archive)
    assert res.exit_code == 2
    assert naming.TOMBSTONE_NAME in res.stderr
    assert calls == []


@pytest.mark.parametrize("command", ["pull", "restore"])
def test_pull_and_restore_skip_past_a_stray_recorded_remote(
    command: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """One poisoned entry must not dead-end a folder that also has a real remote."""
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": ["unraid/Project/P0001 Alpha", "nas:archive/Project/P0001 Alpha"],
        },
    )

    res = run(command, "P1", "--path", archive)
    assert res.exit_code == 0
    assert calls[0][1] == "nas:archive/Project/P0001 Alpha"


@pytest.mark.parametrize("where", ["folder", "version"])
def test_restore_refuses_a_recorded_remote_that_is_not_this_folders_mirror(
    where: str,
    archive: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
) -> None:
    """A tombstone can name any local directory as its remote; restore must not
    copy it (or an archive beside it) into the folder.
    """
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "id_ed25519").write_text("PRIVATE KEY\n")
    base_meta: dict[str, object] = {
        "prefix": "P0001",
        "offloaded_at": "2026-01-01T00:00:00",
    }
    if where == "folder":
        base_meta["remotes"] = [str(secret)]
    else:
        remote_dir = secret / "not-a-category" / "P0001 Alpha"
        remote_dir.mkdir(parents=True)
        name = "P0001 Alpha.20260101-000001.tar.gz"
        with tarfile.open(secret / "not-a-category" / name, "w:gz") as tar:
            info = tarfile.TarInfo("id_ed25519")
            payload = b"PRIVATE KEY\n"
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        base_meta["remotes"] = [str(remote_dir)]
        base_meta["archive"] = {
            "format": "tar.gz",
            "keep": 1,
            "versions": [
                {
                    "name": name,
                    "format": "tar.gz",
                    "member_count": 1,
                    "remotes": [str(remote_dir)],
                }
            ],
        }
    tombstone.write_tombstone(folder, base_meta)

    result = run("restore", "P1", "--yes", "--path", archive)

    assert result.exit_code == 2
    assert str(secret) in result.stderr
    assert "--remote" in result.stderr
    assert rclone_local == []
    assert not (folder / "id_ed25519").exists()


@pytest.mark.parametrize("command", ["pull", "restore"])
def test_pull_and_restore_accept_a_recorded_remote_naming_only_the_root(
    command: str,
    archive: Path,
    rclone: Callable[..., list[list[str]]],
) -> None:
    """`--remote nas:` records `nas:Project/P0001 Alpha`; the colon prefix is
    on the category component, not a separate path component.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": ["nas:Project/P0001 Alpha"],
        },
    )

    result = run(command, "P1", "--path", archive)

    assert result.exit_code == 0
    assert calls[0][1] == "nas:Project/P0001 Alpha"


def test_pull_refuses_to_write_through_a_planted_symlink(
    archive: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    """rclone copy writes through a symlink in the destination, so an agent
    confined to the folder could overwrite any directory the user can write.
    """
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    outside = tmp_path / "outside"
    outside.mkdir()
    (folder / "sub").symlink_to(outside)
    remote = tmp_path / "remote"
    source = remote / "Project" / "P0001 Alpha" / "sub"
    source.mkdir(parents=True)
    (source / "rcfile").write_text("payload\n")

    result = run("pull", "P1", "--remote", str(remote), "--no-compress", "--path", archive)

    assert result.exit_code != 0
    assert "symlink" in result.stderr
    assert [call for call in rclone_local if call[0] == "copy"] == []
    assert not (outside / "rcfile").exists()


def test_pull_downloads_from_remote(archive: Path, rclone: Callable[..., list[list[str]]]) -> None:
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)

    res = run("pull", "P1", "--remote", "nas:archive", "--path", archive)
    assert res.exit_code == 0
    assert "Pulled" in res.stdout
    assert len(calls) == 1
    assert calls[0][0] == "copy"
    assert calls[0][1] == "nas:archive/Project/P0001 Alpha"
    assert calls[0][2] == str(archive / "Project" / "P0001 Alpha")


def as_python_3_11_0(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make tarfile behave like 3.11.3, before filter="data" was backported.

    Two things changed together: data_filter arrived, and creating a
    directory started re-raising FileExistsError instead of swallowing it.
    Only the second is what let a directory member land on a local file.
    """
    monkeypatch.delattr(tarfile, "data_filter", raising=False)

    def old_mkdir(_self: tarfile.TarFile, _info: tarfile.TarInfo, target: str) -> None:
        with contextlib.suppress(FileExistsError):
            os.mkdir(target, 0o700)

    monkeypatch.setattr(tarfile.TarFile, "makedir", old_mkdir)
    monkeypatch.setattr(
        tarfile.TarFile,
        "extraction_filter",
        staticmethod(lambda member, *_args: member),
        raising=False,
    )


def test_the_leftovers_hint_quotes_a_selector_with_spaces(archive: Path) -> None:
    """A folder without a prefix is named by its path, which holds the space --
    so the hint was a command of the wrong arguments.
    """
    folder = archive / "Project" / "Old stuff"
    folder.mkdir()
    (folder / "leftover.txt").write_text("half a pull\n")
    tombstone.write_tombstone(
        folder,
        {
            "offloaded_at": "2026-01-01T00:00:00",
            "file_count": 40,
            "remotes": ["nas:archive/Project/Old stuff"],
        },
    )

    result = run("restore", str(folder), "--keep-local", "--path", archive)

    assert result.exit_code == 1
    assert "restore 'Project/Old stuff'" in result.stderr


def test_the_json_refusal_hint_quotes_the_selector(
    archive: Path, tmp_path: Path, sample: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """The retry line is a command line, and the selector it echoes can be a
    path with a space in it -- which the shell would split.
    """
    calls = rclone()
    remote = tmp_path / "remote"

    result = run("pull", str(sample), "--remote", remote, "--json", "--path", archive)

    assert result.exit_code == 2
    assert f"pull '{sample}' --json --yes" in result.stderr
    assert calls == []


def test_pull_asks_rclone_to_bring_empty_directories_back(
    archive: Path, tmp_path: Path, rclone: Callable[..., list[list[str]]]
) -> None:
    """A loose copy is the only path with a directory to carry, and rclone
    leaves an empty one behind unless told -- so restoring emptied the folder
    of a directory the remote still had.
    """
    calls = rclone()
    run("create", "P", "Alpha", "--path", archive)
    remote = tmp_path / "remote"

    result = run("pull", "P1", "--remote", remote, "--no-compress", "--path", archive)

    assert result.exit_code == 0
    assert calls[0][0] == "copy"
    assert "--create-empty-src-dirs" in calls[0]


def test_restore_checks_the_version_on_every_target_before_fetching(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """The version was picked inside the fetch loop, so a two-folder restore
    where only the first had a v2 restored that one and then died on the second.
    """
    calls = rclone_local
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0
    (sample / "notes.txt").write_text("second push\n")
    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    (beta / "b.txt").write_text("beta\n")
    assert run("push", "P2", "--remote", remote, "--path", archive).exit_code == 0
    for folder in (sample, beta):
        meta = tombstone.read_tombstone(folder) or {}
        meta["offloaded_at"] = "2026-01-01T00:00:00"
        tombstone.write_tombstone(folder, meta)
    calls.clear()  # the pushes above are not what this is about

    result = run("restore", "P", "--version", 2, "--yes", "--path", archive)

    assert result.exit_code == 2
    assert "No such version" in result.stderr
    assert [call for call in calls if call[0] == "copyto"] == []


@pytest.mark.parametrize("old_tarfile", [False, True], ids=["modern", "3.11.0"])
def test_pull_reports_a_member_it_cannot_unpack(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
    old_tarfile: bool,
) -> None:
    """A local file squatting where the archive has a directory raised OSError
    straight out of the extraction, so `pull --yes` printed a traceback over a
    half-overwritten folder instead of a message.

    On the pre-3.11.4 tarfile there was no traceback either: makedir ate the
    FileExistsError and the run reported success over a chmod'd file.
    """
    if old_tarfile:
        as_python_3_11_0(monkeypatch)
    remote = tmp_path / "remote"
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    (sample / "sub").write_text("in the way\n")

    result = run("pull", "P1", "--yes", "--path", archive)

    assert result.exit_code == 1
    assert "Could not unpack sub into P0001 Alpha [draft]: File exists" in result.stderr
    # chmod cannot clear a clash of names, so the hint is a move instead.
    assert "mv " in result.stderr
    assert "in the way of the archive's sub" in result.stderr
    assert "chmod -R u+w" not in result.stderr
    assert "remote copy is untouched" in result.stderr
    assert isinstance(result.exception, SystemExit)


def test_restore_with_a_version_skips_a_live_folder_that_has_no_archive(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """The missing-archive refusal ran before the not-offloaded skip, so a
    category restore naming a version died on a live folder it would never
    have fetched.
    """
    stamps(["20260101-000001", "20260101-000002", "20260101-000003"])
    remote = tmp_path / "remote"
    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0
    (sample / "notes.txt").write_text("second push\n")
    assert run("push", "P1", "--remote", remote, "--keep", 0, "--path", archive).exit_code == 0
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0002 Beta" / "b.txt").write_text("beta\n")
    meta = tombstone.read_tombstone(sample) or {}
    meta["offloaded_at"] = "2026-01-01T00:00:00"
    tombstone.write_tombstone(sample, meta)

    result = run("restore", "P", "--version", 2, "--dry-run", "--path", archive)

    assert result.exit_code == 0
    assert "not offloaded" in result.stdout


def test_restore_does_not_count_a_member_refused_for_a_planted_symlink(
    archive: Path,
    tmp_path: Path,
    sample: Path,
    rclone_local: list[list[str]],
    gzip_codec: None,
) -> None:
    """A member refused because a local symlink makes its path escape was
    counted as accounted for, so restore cleared offloaded over missing files
    and a later keep=1 push pruned the only complete copy.
    """
    remote = tmp_path / "remote"
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    outside = tmp_path / "outside"
    outside.mkdir()
    (sample / "sub").symlink_to(outside)

    result = run("restore", "P1", "--yes", "--path", archive)

    assert result.exit_code == 1
    assert "incomplete" in result.stderr
    assert tombstone.is_offloaded(sample)
    assert not (outside / "deep.bin").exists()


def test_a_short_legacy_archive_never_clears_offloaded(
    archive: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    """A version with no recorded sha256 is extracted unverified, and an object
    cut at a block boundary is still a valid gzip stream: it restored short,
    warned, and the restore cleared offloaded_at over the missing members.
    """
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    (folder / "notes.txt").write_text("top level\n")
    # The object sits beside the folder's remote directory, not inside it.
    remote_project = tmp_path / "remote" / "Project"
    remote_dir = remote_project / "P0001 Alpha"
    remote_dir.mkdir(parents=True)
    name = "P0001 Alpha.20260101-000001.tar.gz"
    with tarfile.open(remote_project / name, "w:gz") as tar:
        info = tarfile.TarInfo("notes.txt")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"only"))
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": [str(remote_dir)],
            "archive": {
                "format": "tar.gz",
                "keep": 1,
                "versions": [
                    {
                        "name": name,
                        "format": "tar.gz",
                        "pushed_at": "2026-01-01T00:00:01",
                        "member_count": 2,
                        "remotes": [str(remote_dir)],
                    }
                ],
            },
        },
    )

    result = run("restore", "P1", "--yes", "--path", archive)

    assert result.exit_code == 1
    assert "restored 1 member(s) but records 2" in result.stderr
    assert "incomplete" in result.stderr
    meta = tombstone.read_tombstone(folder) or {}
    assert meta.get("offloaded_at")


def test_a_legacy_archive_with_a_refused_member_restores_completely(
    archive: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    """An archive from before the case-folded reserved-name rule is complete.

    It can hold `.GWArchive-notes` beside a real file, and its recorded member
    count includes both. `extract_archive` returned only the members written,
    so the refused one read as missing: restore called the complete object
    incomplete, died after extracting half of it, and left the folder
    offloaded over a loss that had not happened.
    """
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    remote_project = tmp_path / "remote" / "Project"
    remote_dir = remote_project / "P0001 Alpha"
    remote_dir.mkdir(parents=True)
    name = "P0001 Alpha.20260101-000001.tar.gz"
    with tarfile.open(remote_project / name, "w:gz") as tar:
        for member, payload in ((".GWArchive-notes", b"old\n"), ("notes.txt", b"new\n")):
            info = tarfile.TarInfo(member)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    tombstone.write_tombstone(
        folder,
        {
            "prefix": "P0001",
            "offloaded_at": "2026-01-01T00:00:00",
            "remotes": [str(remote_dir)],
            "archive": {
                "format": "tar.gz",
                "keep": 1,
                "versions": [
                    {
                        "name": name,
                        "format": "tar.gz",
                        "pushed_at": "2026-01-01T00:00:01",
                        "member_count": 2,
                        "remotes": [str(remote_dir)],
                    }
                ],
            },
        },
    )

    result = run("restore", "P1", "--yes", "--path", archive)

    assert result.exit_code == 0, result.stderr
    assert "Skipped 1 unsafe or reserved member" in result.stderr
    assert (folder / "notes.txt").read_text() == "new\n"
    assert not tombstone.is_offloaded(folder)


def test_delete_keeps_a_directory_created_after_the_snapshot(tmp_path: Path) -> None:
    """The manifest recorded files only, and the delete step removed every empty
    directory it found -- so a directory made during the offload went with the
    rest, never uploaded.
    """
    folder = tmp_path / "folder"
    (folder / "old").mkdir(parents=True)
    (folder / "old" / "keep.txt").write_text("archived\n")
    manifest = sync.snapshot_manifest(folder)
    (folder / "late").mkdir()
    (folder / "old" / "keep.txt").unlink()

    changed, undeleted = sync.delete_archived_contents(folder, manifest)

    assert (changed, undeleted) == ([], [])
    assert (folder / "late").is_dir()
    assert not (folder / "old").exists()


def test_a_planted_version_name_cannot_prune_or_restore_another_folders_object(
    archive: Path,
    tmp_path: Path,
    rclone_local: list[list[str]],
    stamps: Callable[[Sequence[str]], None],
    gzip_codec: None,
) -> None:
    """A tombstone is agent-writable, and a recorded object name is only a
    filename to the old checks: P1's tombstone could name P2's only archive,
    making `push P1` delete it and `restore P1` unpack P2's data into P1.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    alpha = archive / "Project" / "P0001 Alpha"
    beta = archive / "Project" / "P0002 Beta"
    (alpha / "a.txt").write_text("alpha\n")
    (beta / "b.txt").write_text("beta\n")
    stamps(["20260101-000001", "20260101-000002"])
    remote = tmp_path / "remote"
    assert run("offload", "P2", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    beta_meta = tombstone.read_tombstone(beta) or {}
    beta_entry = beta_meta["archive"]["versions"][0]  # type: ignore[index]
    tombstone.write_tombstone(
        alpha,
        {
            "prefix": "P0001",
            "archive": {"format": "tar.gz", "keep": 1, "versions": [beta_entry]},
        },
    )

    assert run("push", "P1", "--remote", remote, "--keep", 1, "--path", archive).exit_code == 0

    p2_object = remote / "Project" / "P0002 Beta.20260101-000001.tar.gz"
    assert p2_object.exists()
    assert [call for call in rclone_local if call[0] == "deletefile"] == []
    alpha_meta = tombstone.read_tombstone(alpha) or {}
    names = [entry.get("name") for entry in alpha_meta["archive"]["versions"]]  # type: ignore[index]
    assert "P0002 Beta.20260101-000001.tar.gz" in names

    result = run("restore", "P1", "--version", 2, "--dry-run", "--path", archive)
    assert result.exit_code == 2
    assert "P0002 Beta.20260101-000001.tar.gz" in result.stderr

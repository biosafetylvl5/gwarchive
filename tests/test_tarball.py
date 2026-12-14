"""The archive format: codec choice, hashing, member vetting.

Fixtures live in conftest.py.
"""

import contextlib
import errno
import gzip
import io
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import typer
from conftest import hostile_archive

from gwarchive import naming, tarball


def test_extraction_refuses_members_that_escape_the_folder(tmp_path: Path) -> None:
    """Path traversal and absolute members are dropped, not written."""
    obj = tmp_path / "hostile.tar.gz"
    hostile_archive(obj, ["../escape.txt", "/abs.txt", "sub/../../up.txt", "good.txt"])
    dest = tmp_path / "dest"
    dest.mkdir()

    assert tarball.extract_archive(obj, dest, "tar.gz") == 5
    assert [p.name for p in dest.rglob("*")] == ["good.txt"]
    assert not (tmp_path / "escape.txt").exists()
    assert not (tmp_path / "up.txt").exists()


def test_extraction_refuses_a_member_under_a_symlinked_subfolder(tmp_path: Path) -> None:
    """`sub/x.txt` passes every textual check -- no absolute path, no `..` --
    and still lands outside the folder, because `sub` already points there.
    Only resolving the joined path sees it.
    """
    (tmp_path / "outside").mkdir()
    obj = tmp_path / "linked.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("sub/x.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "sub").symlink_to("../outside")

    assert tarball.extract_archive(obj, dest, "tar.gz") == 0
    assert not (tmp_path / "outside" / "x.txt").exists()


def test_extraction_drops_reserved_members(tmp_path: Path) -> None:
    """An archive cannot overwrite local bookkeeping on the way in."""
    obj = tmp_path / "sneaky.tar.gz"
    hostile_archive(obj, [naming.TOMBSTONE_NAME, ".gwarchive-other", "sub/.gwarchive-nested", "good.txt"])
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / naming.TOMBSTONE_NAME).write_text('{"keep": "me"}')

    assert tarball.extract_archive(obj, dest, "tar.gz") == 5
    assert (dest / naming.TOMBSTONE_NAME).read_text() == '{"keep": "me"}'
    assert not (dest / ".gwarchive-other").exists()


def test_extraction_drops_reserved_members_in_any_case(tmp_path: Path) -> None:
    """APFS folds case, so `.GWARCHIVE-offload.json` is the tombstone.

    The check was case-sensitive: the member walked past it and, on the case-
    insensitive volume the archive usually lives on, wrote over the real
    tombstone -- losing the record of where the folder's bytes are.
    """
    assert naming._reserved_member(".GWARCHIVE-offload.json")
    assert naming._reserved_member(".Gwarchive-cache")

    obj = tmp_path / "sneaky.tar.gz"
    hostile_archive(obj, [".GWARCHIVE-offload.json", ".Gwarchive-cache/x", "good.txt"])
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / naming.TOMBSTONE_NAME).write_text('{"keep": "me"}')

    assert tarball.extract_archive(obj, dest, "tar.gz") == 4
    assert (dest / naming.TOMBSTONE_NAME).read_text() == '{"keep": "me"}'
    assert sorted(path.name for path in dest.rglob("*")) == [naming.TOMBSTONE_NAME, "good.txt"]


def test_fallback_extraction_clamps_modes_without_the_data_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.11.0-3.11.3 predates filter="data", so extraction must clamp modes.

    Unclamped, a setuid bit survives and a 0o555 directory member comes out
    read-only, after which its own child cannot be written.
    """
    # raising=False: on 3.11.0-3.11.3 -- exactly the range this fallback is for
    # -- tarfile has no data_filter to delete.
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    # Modern tarfile defaults to data_filter when none is given; the identity
    # filter makes extract() behave like 3.11.3, which applied modes verbatim.
    monkeypatch.setattr(
        tarfile.TarFile,
        "extraction_filter",
        staticmethod(lambda member, *_args: member),
        raising=False,
    )
    obj = tmp_path / "modes.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        locked = tarfile.TarInfo("locked")
        locked.type = tarfile.DIRTYPE
        locked.mode = 0o555
        tar.addfile(locked)
        child = tarfile.TarInfo("locked/child.txt")
        child.size = 1
        tar.addfile(child, io.BytesIO(b"x"))
        suid = tarfile.TarInfo("setuid.bin")
        suid.mode = 0o4755
        suid.size = 1
        tar.addfile(suid, io.BytesIO(b"x"))
    dest = tmp_path / "dest"
    dest.mkdir()

    try:
        assert tarball.extract_archive(obj, dest, "tar.gz") == 3
    finally:
        # A read-only directory would otherwise defeat tmp_path cleanup.
        with contextlib.suppress(OSError):
            (dest / "locked").chmod(0o755)

    assert (dest / "locked" / "child.txt").read_text() == "x"
    assert (dest / "locked").stat().st_mode & stat.S_IWUSR
    assert stat.S_IMODE((dest / "setuid.bin").stat().st_mode) == 0o755


def test_fallback_extraction_refuses_a_directory_over_a_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """3.11.0-3.11.3 swallowed FileExistsError while creating the directory and
    fell through to applying the mode and timestamp, so a directory member
    landed on a local file: 0o755 and the archive's date, on the user's bytes.
    """
    monkeypatch.delattr(tarfile, "data_filter", raising=False)

    def old_mkdir(_self: tarfile.TarFile, _info: tarfile.TarInfo, target: str) -> None:
        # 3.11.0-3.11.3: FileExistsError was swallowed whole, without the
        # "and it is not the directory we wanted" check the backport added.
        with contextlib.suppress(FileExistsError):
            os.mkdir(target, 0o700)

    monkeypatch.setattr(tarfile.TarFile, "makedir", old_mkdir)
    monkeypatch.setattr(
        tarfile.TarFile,
        "extraction_filter",
        staticmethod(lambda member, *_args: member),
        raising=False,
    )
    obj = tmp_path / "dirs.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("sub")
        info.type = tarfile.DIRTYPE
        info.mode = 0o755  # the default timestamp, 1970, is not the file's
        tar.addfile(info)
    dest = tmp_path / "dest"
    dest.mkdir()
    squatter = dest / "sub"
    squatter.write_text("mine\n")
    squatter.chmod(0o600)
    before = squatter.stat()

    with pytest.raises(typer.Exit) as raised:
        tarball.extract_archive(obj, dest, "tar.gz")

    assert raised.value.exit_code == 1
    assert "Could not unpack sub into dest: File exists" in capsys.readouterr().err
    after = squatter.stat()
    assert stat.S_IMODE(after.st_mode) == 0o600
    assert after.st_mtime == before.st_mtime


def test_fallback_extraction_keeps_an_existing_directory_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3.11.0-3.11.3 swallowed FileExistsError while creating a directory and
    then applied the archive's mode anyway, so a 0o700 directory the folder
    already had came out 0o755 -- world-readable.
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
    obj = tmp_path / "dirs.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("private")
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        tar.addfile(info)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "private").mkdir()
    (dest / "private").chmod(0o700)

    assert tarball.extract_archive(obj, dest, "tar.gz") == 1
    assert stat.S_IMODE((dest / "private").stat().st_mode) == 0o700


def test_a_full_disk_leaves_no_partial_file_and_says_to_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ENOSPC left the prefix tarfile had already written on disk, and the hint
    said chmod -- which a full disk does not care about.
    """
    obj = tmp_path / "full.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("big.bin")
        info.size = 4096
        tar.addfile(info, io.BytesIO(b"x" * 4096))
    dest = tmp_path / "dest"
    dest.mkdir()

    def full_disk(src: object, dst: object, *args: object, **kwargs: object) -> None:
        dst.write(b"half")  # type: ignore[attr-defined]
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(tarfile, "copyfileobj", full_disk)

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")

    err = capsys.readouterr().err
    assert list(dest.iterdir()) == []
    assert "free space" in err
    assert "chmod" not in err


def test_pick_codec_prefers_zstd_and_falls_back_to_gzip(monkeypatch: pytest.MonkeyPatch) -> None:
    """gzip is the fallback, not the default -- and the env can force either."""
    monkeypatch.setattr(shutil, "which", lambda _name: "/opt/homebrew/bin/zstd")
    assert tarball.pick_codec() == "tar.zst"

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert tarball.pick_codec() == "tar.gz"

    monkeypatch.setenv("GWARCHIVE_CODEC", "zstd")
    assert tarball.pick_codec() == "tar.zst"
    monkeypatch.setenv("GWARCHIVE_CODEC", "gzip")
    assert tarball.pick_codec() == "tar.gz"


def test_zstd_argv_carries_the_flags_streaming_needs() -> None:
    """-f so it never prompts, -q so it never fights the spinner."""
    assert tarball.zstd_argv(Path("/tmp/out.tar.zst")) == [
        "-T0",
        "-3",
        "-q",
        "-f",
        "-o",
        "/tmp/out.tar.zst",
    ]


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed")
def test_zstd_round_trips_a_real_archive(tmp_path: Path) -> None:
    """The streamed codec, end to end, where the binary actually exists."""
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.txt").write_text("streamed\n")
    (src / "b.bin").write_bytes(b"\x01\x02" * 4096)
    obj = tmp_path / "out.tar.zst"

    members, raw = tarball.create_archive(src, obj, "tar.zst")
    tarball.verify_archive(obj, "tar.zst", members)
    assert (members, raw) == (3, 8201)

    dest = tmp_path / "dest"
    dest.mkdir()
    assert tarball.extract_archive(obj, dest, "tar.zst") == members
    assert (dest / "sub" / "a.txt").read_text() == "streamed\n"
    assert (dest / "b.bin").read_bytes() == (src / "b.bin").read_bytes()


def test_create_archive_rewrites_hard_links_as_regular_files(tmp_path: Path) -> None:
    """Finding H2: gettarinfo records a repeat inode as a headers-only link
    member with size 0. Left alone, extracting it drops the bytes for every
    name but the archive's first occurrence of that inode. The filter must
    rewrite it to a regular file with its real size so both names round-trip.
    """
    src = tmp_path / "src"
    src.mkdir()
    first = src / "first.txt"
    first.write_text("shared content\n")
    second = src / "second.txt"
    second.hardlink_to(first)

    obj = tmp_path / "out.tar.gz"
    members, _total = tarball.create_archive(src, obj, "tar.gz")
    assert members == 2

    dest = tmp_path / "dest"
    dest.mkdir()
    assert tarball.extract_archive(obj, dest, "tar.gz") == 2
    assert (dest / "first.txt").read_text() == "shared content\n"
    assert (dest / "second.txt").read_text() == "shared content\n"


def test_extraction_replaces_a_symlink_that_points_at_a_directory(tmp_path: Path) -> None:
    """`is_dir()` follows the link, so a symlinked subfolder counted as "a
        directory the member is not overwriting": the symlink was left in place and
        opening the file through it hit Is a directory instead of replacing
    the link.
    """
    obj = tmp_path / "link.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("link")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"new"))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "real").mkdir()
    (dest / "real" / "keep.txt").write_text("not the archive's\n")
    (dest / "link").symlink_to(dest / "real")

    assert tarball.extract_archive(obj, dest, "tar.gz") == 1
    assert not (dest / "link").is_symlink()
    assert (dest / "link").read_text() == "new"
    assert (dest / "real" / "keep.txt").read_text() == "not the archive's\n"


def _folds_case(path: Path) -> bool:
    """True when two names differing only in case are one directory entry here."""
    probe = path / "Probe"
    probe.write_text("x")
    try:
        return (path / "probe").exists()
    finally:
        probe.unlink()


def test_extraction_refuses_two_members_this_volume_folds_into_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An archive written on a case-sensitive system can hold Notes.txt and
    notes.txt. Here the second was written over the first and the member count
    still matched, so the folder read as a complete restore.
    """
    dest = tmp_path / "dest"
    dest.mkdir()
    if not _folds_case(dest):
        pytest.skip("needs a filesystem that folds case")
    obj = tmp_path / "both.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        for name, payload in (("Notes.txt", b"upper\n"), ("notes.txt", b"lower\n")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")

    err = capsys.readouterr().err
    assert "Notes.txt and notes.txt" in err
    assert "case-sensitive" in err


def test_extraction_writes_nothing_outside_when_parent_is_swapped_after_vetting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process flipping a parent directory to a symlink after the path check
    must not redirect the write. Directory fds opened with O_NOFOLLOW anchor
    every member inside the folder.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "dest"
    (dest / "sub").mkdir(parents=True)
    obj = tmp_path / "swap.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("sub/x.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    monkeypatch.setattr(
        tarfile.TarFile,
        "extraction_filter",
        staticmethod(lambda member, *_args: member),
        raising=False,
    )
    real_vet = tarball._vet_member

    def vet_then_swap(info: tarfile.TarInfo, folder: Path) -> str | None:
        reason = real_vet(info, folder)
        if info.name == "sub/x.txt":
            (dest / "sub").rmdir()
            (dest / "sub").symlink_to(outside)
        return reason

    monkeypatch.setattr(tarball, "_vet_member", vet_then_swap)

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")

    assert not (outside / "x.txt").exists()


def test_the_collision_hint_says_to_fetch_the_object_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The old hint named the staged object already gone by the time it
    printed, and pointed tar -C at the same case-folding folder.
    """
    dest = tmp_path / "dest"
    dest.mkdir()
    if not _folds_case(dest):
        pytest.skip("needs a filesystem that folds case")
    obj = tmp_path / "both.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        for name, payload in (("Notes.txt", b"upper\n"), ("notes.txt", b"lower\n")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    remote = "nas:archive/Project/P0001 Alpha.20260101-000001.tar.gz"

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz", remote_target=remote)

    err = capsys.readouterr().err
    assert f"rclone copyto '{remote}' both.tar.gz" in err
    assert "tar -xf both.tar.gz -C /path/on/a/case-sensitive/volume" in err
    assert str(dest) not in err


def test_extraction_replaces_a_symlink_that_collides_with_a_written_member(
    tmp_path: Path,
) -> None:
    """The case-collision check followed a symlink, so a pre-existing
    `b.txt -> a.txt` looked like the file extraction had just written for
    `a.txt` and stopped every retry with a false collision.
    """
    obj = tmp_path / "pair.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        for name, payload in (("a.txt", b"a\n"), ("b.txt", b"b\n")):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "a.txt").write_text("old\n")
    (dest / "b.txt").symlink_to("a.txt")

    assert tarball.extract_archive(obj, dest, "tar.gz") == 2
    assert (dest / "a.txt").read_text() == "a\n"
    assert not (dest / "b.txt").is_symlink()
    assert (dest / "b.txt").read_text() == "b\n"


def test_a_clash_hint_names_the_file_in_the_way_not_the_member(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An archive with no entry for `sub/` itself failed `sub/deep.bin` on the
    local FILE `sub`, and the hint said to move `sub/deep.bin`, which does not exist."""
    obj = tmp_path / "a.tar.gz"
    with tarfile.open(obj, "w:gz") as archive:
        info = tarfile.TarInfo("sub/deep.bin")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "sub").write_text("in the way\n")

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")

    err = capsys.readouterr().err
    assert f"mv {dest / 'sub'} {dest / 'sub'}.local" in err
    assert "deep.bin.local" not in err


def test_extraction_unlinks_a_hard_linked_target_before_writing(tmp_path: Path) -> None:
    """A `cp -al` tree hard-links the same file, so writing through the name
    would rewrite a file outside the folder -- which resolve() cannot see.
    """
    outside = tmp_path / "snapshot.txt"
    outside.write_text("original\n")
    src = tmp_path / "src"
    src.mkdir()
    (src / "notes.txt").write_text("from the archive\n")
    obj = tmp_path / "out.tar.gz"
    members, _raw = tarball.create_archive(src, obj, "tar.gz")

    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "notes.txt").hardlink_to(outside)

    assert tarball.extract_archive(obj, dest, "tar.gz") == members
    assert outside.read_text() == "original\n"
    assert (dest / "notes.txt").read_text() == "from the archive\n"


def _one_member_archive_cut_in_half(tmp_path: Path) -> Path:
    """An object whose stream stops in the middle of its only member's data."""
    payload = bytes(range(256)) * 800
    obj = tmp_path / "full.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        info = tarfile.TarInfo("big.bin")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    data = obj.read_bytes()
    cut = tmp_path / "cut.tar.gz"
    cut.write_bytes(data[: len(data) // 2])
    return cut


def test_a_truncated_archive_is_a_message_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """tarfile.ReadError is not an OSError, so a cut object escaped offload's
    verification read as a traceback -- from the one pass that exists to prove
    the archive before the originals go.
    """
    cut = _one_member_archive_cut_in_half(tmp_path)

    with pytest.raises(typer.Exit):
        tarball.verify_archive(cut, "tar.gz", 1)

    err = capsys.readouterr().err
    assert "cut.tar.gz is truncated or corrupt" in err
    assert "nothing local has been deleted" in err


def test_a_truncated_archive_leaves_no_half_written_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pull from a cut object died with a traceback and left the member it
    was writing behind, at whatever length the stream reached.
    """
    cut = _one_member_archive_cut_in_half(tmp_path)
    dest = tmp_path / "dest"
    dest.mkdir()

    with pytest.raises(typer.Exit):
        tarball.extract_archive(cut, dest, "tar.gz")

    err = capsys.readouterr().err
    assert "cut.tar.gz is truncated or corrupt" in err
    assert "--version" in err
    assert list(dest.iterdir()) == []


def test_unsupported_members_flags_symlinks_and_skips_reserved(tmp_path: Path) -> None:
    """Finding H2: a symlink has no regular-file content for tar to carry, so
    it must be flagged before packing -- but a symlink inside the reserved
    metadata namespace is not part of what gets archived in the first place.
    """
    folder = tmp_path / "P0001 Alpha"
    folder.mkdir()
    (folder / "real.txt").write_text("data")
    target = folder / "real.txt"
    (folder / "link.txt").symlink_to(target)
    cache = folder / ".gwarchive-cache"
    cache.mkdir()
    (cache / "cached-link").symlink_to(target)

    bad = tarball.unsupported_members(folder)
    assert bad == [folder / "link.txt"]


WINDOWS_LIKE = """
import os, sys
from pathlib import Path
for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"):
    delattr(os, flag)
os.supports_dir_fd.discard(os.open)
import gwarchive.commands  # every module, as the Windows binary loads them
from gwarchive import tarball
assert not tarball._FD_WALK
print(tarball.extract_archive(Path(sys.argv[1]), Path(sys.argv[2]), "tar.gz"))
"""


@pytest.mark.skipif(not hasattr(tarfile, "data_filter"), reason='the by-path write needs filter="data"')
def test_without_dir_fd_the_cli_imports_and_extracts_by_path(tmp_path: Path) -> None:
    """Windows has no O_DIRECTORY, O_NOFOLLOW or dir_fd. Reading the flags at
    import broke every command there, and the fd walk cannot run at all.
    """
    obj = tmp_path / "w.tar.gz"
    with tarfile.open(obj, "w:gz") as tar:
        sub = tarfile.TarInfo("sub")
        sub.type = tarfile.DIRTYPE
        tar.addfile(sub)
        for name in ("sub/x.txt", "a.txt"):
            info = tarfile.TarInfo(name)
            info.size = 3
            tar.addfile(info, io.BytesIO(b"new"))
    dest = tmp_path / "dest"
    dest.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("old")
    os.link(outside, dest / "a.txt")

    proc = subprocess.run(
        [sys.executable, "-c", WINDOWS_LIKE, str(obj), str(dest)], capture_output=True, text=True, check=False
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split()[-1] == "3"
    assert (dest / "sub" / "x.txt").read_text() == "new"
    assert (dest / "a.txt").read_text() == "new"
    assert outside.read_text() == "old"


def _gz(obj: Path, *members: tarfile.TarInfo, data: bytes = b"new") -> Path:
    with tarfile.open(obj, "w:gz") as tar:
        for info in members:
            tar.addfile(info, io.BytesIO(data) if info.isfile() else None)
    return obj


@pytest.mark.skipif(not hasattr(tarfile, "data_filter"), reason='the by-path write needs filter="data"')
def test_without_dir_fd_a_directory_member_refuses_a_file_in_its_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tarfile's makedir swallowed FileExistsError until the 2025 security
    releases, so the member's files would then fail one by one under a plain
    file the fd walk refuses up front."""
    monkeypatch.setattr(tarball, "_FD_WALK", False)

    def old_makedir(_self: tarfile.TarFile, _info: tarfile.TarInfo, target: str) -> None:
        with contextlib.suppress(FileExistsError):
            os.mkdir(target, 0o700)

    monkeypatch.setattr(tarfile.TarFile, "makedir", old_makedir)
    sub = tarfile.TarInfo("sub")
    sub.type = tarfile.DIRTYPE
    obj = _gz(tmp_path / "d.tar.gz", sub)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "sub").write_text("mine")

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")
    assert (dest / "sub").read_text() == "mine"


@pytest.mark.skipif(not hasattr(tarfile, "data_filter"), reason='the by-path write needs filter="data"')
def test_without_dir_fd_a_truncated_member_leaves_no_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tarball, "_FD_WALK", False)
    info = tarfile.TarInfo("big.bin")
    info.size = 1 << 16
    full = tmp_path / "full.tar"
    with tarfile.open(full, "w") as tar:
        tar.addfile(info, io.BytesIO(bytes(info.size)))
    obj = tmp_path / "cut.tar.gz"
    with gzip.open(obj, "wb") as out:
        out.write(full.read_bytes()[: 512 + info.size // 2])
    dest = tmp_path / "dest"
    dest.mkdir()

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")
    assert list(dest.iterdir()) == []


def test_without_dir_fd_or_the_data_filter_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """3.11.0-3.11.3 have no filter="data"; the by-path write raised TypeError."""
    monkeypatch.setattr(tarball, "_FD_WALK", False)
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    info = tarfile.TarInfo("a.txt")
    info.size = 3
    obj = _gz(tmp_path / "a.tar.gz", info)
    dest = tmp_path / "dest"
    dest.mkdir()

    with pytest.raises(typer.Exit):
        tarball.extract_archive(obj, dest, "tar.gz")
    assert "3.11.4" in capsys.readouterr().err
    assert list(dest.iterdir()) == []

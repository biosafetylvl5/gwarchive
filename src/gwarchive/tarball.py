"""The archive format: codec choice, tar streaming, hashing, and the version index.

Named tarball rather than archive because "archive" already means three other
things here -- the `A` category, the base directory (require_archive,
iter_archive_folders), and the pytest fixture for a populated tree. The module
claims only the fourth.

Writer and reader stay together: _vet_member is the path-traversal guard for
extraction and _tar_stream is the codec context manager both directions share.
Splitting them would split the two halves of one format contract.

Extraction vets every member on every Python rather than trusting tarfile's
filter="data": that landed in 3.12 and was backported to 3.11.4, while
requires-python admits 3.11.0 -- and CI resolves '3.11' to the newest patch, so
the vulnerable range is exactly the range nothing exercises.

The object extension is the codec's own on purpose. Lose the tombstone entirely
and `zstd -d < x.tar.zst | tar -tvf -` is still a complete recovery path, which
would not be true if the codec lived only in JSON.

This is a SEAM module (with `clock`, `external` and `forge`): the suite patches
pick_codec and create_archive, so callers import the MODULE and write
tarball.pick_codec().
"""

# cspell:ignore EEXIST EISDIR ENOTDIR
import contextlib
import errno
import hashlib
import os
import shlex
import shutil
import stat
import subprocess
import tarfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import typer

from gwarchive import external
from gwarchive.external import tail
from gwarchive.naming import TOMBSTONE_NAME, _reserved_member
from gwarchive.output import die, program, warn
from gwarchive.tombstone import _mstr, get_recorded_remotes

# The archive formats push and offload can write. The extension is deliberately
# the codec's own: lose the tombstone entirely and
# ``zstd -d < x.tar.zst | tar -tvf -`` is still a complete recovery path, which
# would not be true if the codec lived only in JSON.
ARCHIVE_FORMATS = ("tar.zst", "tar.gz")


# Read size for the object hash. Big enough that hashing a multi-gigabyte
# archive is one sequential pass, small enough to stay off the heap.
HASH_CHUNK = 1 << 20


def pick_codec() -> str:
    """The archive format to write: zstd when its binary is there, gzip otherwise.

    ``$GWARCHIVE_CODEC`` forces one. This function is the seam tests
    monkeypatch, because forcing gzip runs the whole create/verify/extract path
    with no external binary at all -- and CI has neither zstd nor rclone.
    """
    forced = os.environ.get("GWARCHIVE_CODEC", "").strip().lower()
    if forced in ("zstd", "zst", "tar.zst"):
        return "tar.zst"
    if forced in ("gzip", "gz", "tar.gz"):
        return "tar.gz"
    return "tar.zst" if shutil.which("zstd") else "tar.gz"


def zstd_argv(out: Path) -> list[str]:
    """Compression flags for a streamed write. Pure, so tests need no binary.

    ``-f`` because zstd otherwise refuses an existing output and prompts on a
    TTY, ``-q`` because its progress meter would fight the Rich spinner, and
    ``-3`` spelled out because that speed/ratio point is a decision here: the
    network is the bottleneck this feature exists to relieve, not the CPU.
    """
    return ["-T0", "-3", "-q", "-f", "-o", str(out)]


def archive_object_name(folder_name: str, stamp: str, codec: str) -> str:
    """``P0001 Alpha.20260909-101530.tar.zst``."""
    return f"{folder_name}.{stamp}.{codec}"


def _plain_object_name(object_name: str) -> str:
    """A recorded object name, or die. It is a FILENAME and never a path.

    `.gwarchive-offload.json` lives inside the folder, so anything able to
    write to the folder can write what this returns -- which `g agent` makes
    routine, since a launched agent has exactly that access. The name then
    builds two paths, and both escape:

    * ``Path(tmp) / name`` is just ``name`` when it is absolute, so pull's
      staging write lands wherever the tombstone says. With the recorded
      remote pointed inside the folder, the copy reads an attacker-supplied
      payload and writes it over any file the user can write.
    * the sibling join below walks out of the remote on ``..`` segments, and
      prune hands the result to ``rclone deletefile``.

    Everything the tool itself records comes from ``Path.name``, so refusing
    anything else costs nothing. Refused rather than sanitised: a repaired
    name would not match the object on the remote anyway, and a tombstone
    this wrong is either corruption or an attack -- both worth stopping.
    """
    if (
        not object_name
        or object_name in (".", "..")
        or "/" in object_name
        or "\\" in object_name
        or "\x00" in object_name
        or PurePosixPath(object_name).is_absolute()
    ):
        raise die(
            f"{TOMBSTONE_NAME} records an object name that is not a plain filename: {object_name!r}",
            code=2,
            fix="the tombstone has been tampered with or corrupted; check it before retrying",
        )
    return object_name


def remote_archive_object(recorded_dir: str, object_name: str) -> str:
    """The object path *beside* a folder's remote directory, not inside it.

    See AGENTS.md, "Remote sync", for the layout this produces and why
    sibling placement is what keeps a later --no-compress push from dragging a
    stale tarball down into the live folder.

    Every caller funnels through here -- pull, restore and prune with a name
    out of the tombstone, push with one it just generated -- which is what
    makes it the place to refuse a name that is really a path.
    """
    object_name = _plain_object_name(object_name)
    base = recorded_dir.rstrip("/")
    head, sep, _ = base.rpartition("/")
    return f"{head}{sep}{object_name}" if sep else object_name


def file_sha256(path: Path) -> str:
    """SHA-256 of a file, streamed a chunk at a time."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _tar_stream(path: Path, codec: str, *, write: bool) -> Iterator[tarfile.TarFile]:
    """A sequential tar over either codec, in either direction.

    A zstd stream lives on a pipe, so the archive is non-seekable: ``r|`` and
    ``w|`` only, and no ``getmembers()`` up front. gzip goes through the same
    shape so neither the add loop nor the vetting loop is written twice.

    Two orderings here are load-bearing: ``tarfile`` closes *inside* the try,
    before the pipe, and the gzip write stays ``w:gz`` rather than ``w|gz``.
    """
    if codec != "tar.zst":
        with tarfile.open(path, "w:gz" if write else "r|gz") as archive:
            yield archive
        return

    doing = "writing" if write else "reading"
    if write:
        proc = external.run_zstd(zstd_argv(path), stdin=subprocess.PIPE)
        stream = proc.stdin
    else:
        proc = external.run_zstd(["-d", "-c", "-q", str(path)], stdout=subprocess.PIPE)
        stream = proc.stdout
    if stream is None:
        raise die(f"zstd gave us no stream for {doing} {path.name}")
    try:
        with tarfile.open(fileobj=stream, mode="w|" if write else "r|") as archive:
            yield archive
    finally:
        # Closing the pipe is what tells zstd to finish; waiting is what stops
        # a tarfile error from leaking a process on it.
        stream.close()
        proc.wait()
    if proc.returncode != 0:
        raise die(f"zstd exited with code {proc.returncode} {doing} {path.name}")


def create_archive(folder: Path, out: Path, codec: str) -> tuple[int, int]:
    """Pack ``folder`` into ``out``. Returns (member count, uncompressed bytes).

    Members are relative to the folder -- ``sub/f.txt``, never
    ``P0001 Alpha/sub/f.txt``. Rooting them at the folder name would bake the
    name into the archive, so ``rename`` would break the round trip, and would
    force extraction one level up into the category directory. Relative members
    mean extraction targets the folder itself and can never write above it.

    The counts come from this walk, the one that writes the archive, rather
    than from a second ``compute_folder_stats`` pass: two walks can disagree
    when a sync daemon touches the tree mid-flight, and ``stat`` counts a
    symlink as its target's bytes where tar stores a 0-byte link member.
    """
    members = 0
    total = 0

    def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
        nonlocal members, total
        # Returning None prunes a directory subtree whole, so a .gwarchive-
        # cache directory is skipped along with everything under it.
        if any(_reserved_member(part) for part in info.name.split("/")):
            return None
        if info.islnk():
            # gettarinfo recorded a repeat inode as a headers-only link member
            # with size 0 -- tarfile's own round trip for it. add() re-checks
            # isreg() on what this filter returns, and then reads the file
            # again by ITS OWN path (not the first occurrence's), so turning
            # the type back to a regular file is what makes the data follow.
            info.type = tarfile.REGTYPE
            info.linkname = ""
            with contextlib.suppress(OSError):
                info.size = (folder / info.name).stat().st_size
        members += 1
        total += info.size
        return info

    def _add_children(archive: tarfile.TarFile, items: Sequence[Path]) -> None:
        # A sync daemon touching the tree mid-walk -- the exact case this
        # function's counting is written for -- raises out of tarfile.add. Every
        # other failure in this layer is a message with a way out; this one was
        # a traceback.
        try:
            for item in items:
                archive.add(item, arcname=item.name, filter=keep)
        except OSError as exc:
            raise die(
                f"Could not pack {folder.name}: {exc.strerror or exc}",
                fix=f"chmod -R +r {shlex.quote(str(folder))}   # then retry; nothing has been deleted",
            ) from exc

    with _tar_stream(out, codec, write=True) as archive:
        _add_children(archive, sorted(folder.iterdir(), key=lambda item: item.name))

    return members, total


def unsupported_members(folder: Path) -> list[Path]:
    """Non-reserved entries that cannot round-trip through this format.

    Hard links are handled by ``create_archive``'s filter, but a symlink, a
    fifo, a socket or a device node has no regular-file content for tar to
    carry -- real-world cases are ``.venv/bin/python*``, bundled frameworks
    and ``cp -al`` trees. ``followlinks=False`` so a symlinked directory is
    reported once, as itself, rather than walked into.
    """
    found: list[Path] = []
    for root, dirs, files in os.walk(folder, followlinks=False):
        root_path = Path(root)
        kept_dirs = []
        for name in dirs:
            candidate = root_path / name
            if _reserved_member(name):
                continue
            if candidate.is_symlink():
                found.append(candidate)
            else:
                kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in files:
            if _reserved_member(name):
                continue
            candidate = root_path / name
            if candidate.is_symlink() or not candidate.is_file():
                found.append(candidate)
    return found


def verify_archive(path: Path, codec: str, expected_members: int) -> None:
    """Read the finished archive back and confirm it holds what we packed.

    Only ``offload`` calls this. It is a full re-read, and offload is the one
    command that deletes the originals, so a silently truncated archive would
    be data loss rather than an inconvenience. ``push`` keeps the local copy
    and skips the pass.
    """
    found = 0
    try:
        with _tar_stream(path, codec, write=False) as archive:
            for _ in archive:
                found += 1
    except (tarfile.TarError, EOFError) as exc:
        # A cut stream is tarfile's ReadError; gzip's own truncation signal is
        # EOFError. Neither is an OSError, so both escaped as a traceback.
        raise die(
            f"{path.name} is truncated or corrupt: {exc}",
            fix="Retry the offload -- nothing local has been deleted.",
        ) from exc
    if found != expected_members:
        raise die(
            f"{path.name} holds {found} member(s), expected {expected_members}.",
            fix="Retry the offload -- nothing local has been deleted.",
        )


def _vet_member(info: tarfile.TarInfo, folder: Path) -> str | None:
    """None when a member is safe to write under ``folder``, else why not.

    ``"member"`` is a refusal caused by the member itself -- an absolute path,
    ``..``, a reserved name, or something other than a plain file or
    directory. ``"local"`` is a safe-looking member whose path escapes only
    because a local symlink points out of the folder.

    Run on every member on every Python, not just where ``filter="data"`` is
    missing. ``tarfile``'s own filter landed in 3.12 and was backported to
    3.11.4, while the PEP 723 pin admits 3.11.0 -- and CI resolves '3.11' to
    the newest patch release, so the vulnerable range is exactly the range
    nothing exercises.

    Symlinks and hardlinks are refused rather than followed. That makes
    push -> pull not round-trip faithful for links, which matches today:
    ``rclone copy`` skips them too unless given ``-L``.
    """
    name = info.name
    if not name or name.startswith("/"):
        return "member"
    if not (info.isfile() or info.isdir()):
        return "member"
    parts = name.split("/")
    if any(part == ".." for part in parts):
        return "member"
    if any(_reserved_member(part) for part in parts):
        return "member"
    root = folder.resolve()
    dest = (root / name).resolve()
    if dest == root or root in dest.parents:
        return None
    return "local"


# Spelled through getattr: neither flag exists on Windows, and a missing one is
# an AttributeError at IMPORT of a module every command loads (see agentconf).
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
# shortcut: Windows has no dir_fd, so there members are written by path through
# tarfile's data filter, which keeps the vet-then-write race the fd walk closes
# (planting a symlink there needs privileges). Port the walk if agents run there.
_FD_WALK = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")


def _member_parts(name: str) -> list[str]:
    return [part for part in name.split("/") if part not in ("", ".")]


@contextmanager
def _parent_dir(root_fd: int, parts: Sequence[str]) -> Iterator[int]:
    """Open each parent component below root_fd without following symlinks,
    creating missing directories as needed."""
    opened: list[int] = []
    current = root_fd
    try:
        for part in parts:
            try:
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=current)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o777, dir_fd=current)
                nxt = os.open(part, _DIR_OPEN_FLAGS, dir_fd=current)
            opened.append(nxt)
            current = nxt
        yield current
    finally:
        for fd in reversed(opened):
            with contextlib.suppress(OSError):
                os.close(fd)


def _clamped_mode(mode: int) -> int:
    """No high bits, no group/other write, owner rw -- as tarfile's data filter
    does. Applied here on every Python because extraction no longer calls
    tarfile.extract."""
    mode &= 0o755
    if not mode & 0o100:
        mode &= ~0o111
    return mode | 0o600


def _unpack_fix(info: tarfile.TarInfo, folder: Path, exc: OSError) -> str:
    """The hint for an unpack failure: the obstacle, full disk, or permission."""
    folder_arg = shlex.quote(str(folder))
    if exc.errno in (errno.EEXIST, errno.EISDIR, errno.ENOTDIR):
        target = folder / info.name
        # The thing in the way can be a FILE where a parent directory of the
        # member belongs, not the member itself.
        obstacle = next(
            (
                p
                for p in [*reversed(target.parents), target]
                if p.is_relative_to(folder) and p != folder and os.path.lexists(p) and not p.is_dir()
            ),
            target,
        )
        aside = shlex.quote(str(obstacle))
        return (
            f"mv {aside} {shlex.quote(str(obstacle) + '.local')}"
            f"   # in the way of the archive's {shlex.quote(info.name)}"
            " -- move it aside, then retry; the remote copy is untouched"
        )
    if exc.errno == errno.ENOSPC:
        # A full disk leaves a prefix of the member behind and chmod has
        # nothing to do with it.
        return f"df -h {folder_arg}   # free space, then retry; the remote copy is untouched"
    return f"chmod -R u+w {folder_arg}   # then retry; the remote copy is untouched"


def _write_dir(info: tarfile.TarInfo, parent_fd: int, leaf: str) -> None:
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISDIR(st.st_mode):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), info.name)
        dir_fd = os.open(leaf, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
        try:
            if info.mtime is not None:
                os.utime(dir_fd, (info.mtime, info.mtime))
        finally:
            os.close(dir_fd)
        return
    os.mkdir(leaf, 0o777, dir_fd=parent_fd)
    dir_fd = os.open(leaf, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    try:
        os.fchmod(dir_fd, _clamped_mode(info.mode))
        if info.mtime is not None:
            os.utime(dir_fd, (info.mtime, info.mtime))
    finally:
        os.close(dir_fd)


def _collision(prior: str, info: tarfile.TarInfo, archive_name: str, remote_target: str | None) -> typer.Exit:
    return die(
        f"{archive_name} holds {prior} and {info.name}, which are one file here.",
        fix=(
            f"rclone copyto {shlex.quote(remote_target or archive_name)}"
            f" {shlex.quote(archive_name)}"
            f" && tar -xf {shlex.quote(archive_name)}"
            " -C /path/on/a/case-sensitive/volume"
            "   # fetch the object again and extract onto a case-sensitive"
            " volume: the archive came from one, so both members are real"
        ),
    )


def _write_by_path(
    archive: tarfile.TarFile,
    info: tarfile.TarInfo,
    folder: Path,
    claimed: dict[tuple[int, int], str],
    *,
    archive_name: str,
    remote_target: str | None,
) -> tuple[int, int] | None:
    """The member written by path, where there is no dir_fd (Windows)."""
    target = folder / info.name
    occupied = os.path.lexists(target) and (target.is_symlink() or not target.is_dir())
    if info.isdir() and occupied:
        # tarfile's makedir swallows FileExistsError; _write_dir refuses.
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), info.name)
    if info.isfile() and occupied:
        found = target.lstat()
        prior = claimed.get((found.st_dev, found.st_ino))
        if prior is not None:
            raise _collision(prior, info, archive_name, remote_target)
        # Unlinked first, for the same hard-link reason as _write_file.
        target.unlink()
    try:
        archive.extract(info, path=str(folder), filter="data")
    except (OSError, tarfile.TarError, EOFError):
        # A truncated stream leaves a partial file, as in _write_file.
        if info.isfile():
            with contextlib.suppress(OSError):
                target.unlink()
        raise
    if not info.isfile():
        return None
    found = target.stat()
    return (found.st_dev, found.st_ino)


def _write_file(
    archive: tarfile.TarFile,
    info: tarfile.TarInfo,
    parent_fd: int,
    leaf: str,
    claimed: dict[tuple[int, int], str],
    *,
    archive_name: str,
    remote_target: str | None,
) -> tuple[int, int]:
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), info.name)
        prior = claimed.get((st.st_dev, st.st_ino))
        if prior is not None:
            raise _collision(prior, info, archive_name, remote_target)
        # Unlinked, not truncated in place: a hard link would rewrite a file
        # outside the folder, and a symlink would write through to its target.
        os.unlink(leaf, dir_fd=parent_fd)
    mode = _clamped_mode(info.mode)
    fd = os.open(
        leaf,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        mode,
        dir_fd=parent_fd,
    )
    try:
        source = archive.extractfile(info)
        if source is None:
            raise tarfile.TarError(f"no data for {info.name}")
        dst = os.fdopen(fd, "wb", buffering=0, closefd=False)
        try:
            tarfile.copyfileobj(source, dst)  # type: ignore[attr-defined]
        finally:
            dst.close()
        os.fchmod(fd, mode)
        if info.mtime is not None:
            os.utime(fd, (info.mtime, info.mtime))
        written = os.fstat(fd)
    except (OSError, tarfile.TarError, EOFError):
        with contextlib.suppress(OSError):
            os.unlink(leaf, dir_fd=parent_fd)
        raise
    finally:
        os.close(fd)
    return (written.st_dev, written.st_ino)


def _extract_member(
    archive: tarfile.TarFile,
    info: tarfile.TarInfo,
    folder: Path,
    folder_fd: int,
    claimed: dict[tuple[int, int], str],
    *,
    archive_name: str,
    remote_target: str | None,
) -> tuple[int, int] | None:
    """Write one vetted member through directory fds. Returns the new file's
    identity, or None for a directory."""
    parts = _member_parts(info.name)
    try:
        if not _FD_WALK:
            return _write_by_path(
                archive, info, folder, claimed, archive_name=archive_name, remote_target=remote_target
            )
        if not parts:
            if not info.isdir():
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), info.name)
            if info.mtime is not None:
                os.utime(folder_fd, (info.mtime, info.mtime))
            return None
        with _parent_dir(folder_fd, parts[:-1]) as parent_fd:
            if info.isdir():
                _write_dir(info, parent_fd, parts[-1])
                return None
            return _write_file(
                archive,
                info,
                parent_fd,
                parts[-1],
                claimed,
                archive_name=archive_name,
                remote_target=remote_target,
            )
    except OSError as exc:
        raise die(
            f"Could not unpack {info.name} into {folder.name}: {exc.strerror or exc}",
            fix=_unpack_fix(info, folder, exc),
        ) from exc


def extract_archive(path: Path, folder: Path, codec: str, *, remote_target: str | None = None) -> int:
    """Unpack ``path`` into ``folder``. Returns the members it accounted for.

    That is every member written plus every one refused for being the member
    it is (reserved name, not a file or directory, absolute, ``..``, or a link
    member), because callers compare the count with the archive's recorded
    member count: such a refused member did arrive, and counting it as missing
    made a complete archive from before case-folded reserved names read as
    truncated. A member refused only because a local symlink made its path
    escape is NOT accounted for: the archive holds data the folder is missing.

    Vetted and extracted one member at a time, because the stream is not
    seekable. An unsafe or reserved member is dropped with a warning rather
    than aborting a restore that is otherwise sound. Every write goes through
    directory fds opened with O_NOFOLLOW, so a parent directory swapped for a
    symlink after vetting cannot redirect it outside the folder.
    """
    written = 0
    refused = 0
    accounted_refused = 0
    # (st_dev, st_ino) -> the member that wrote it. On a volume that folds case
    # or Unicode normalization, two members can name one file: the second
    # overwrote the first and the count still matched.
    # shortcut: files only; directories differing in case merge without
    # overwriting anything, so they are not refused. Upgrade if a member count
    # check ever needs them.
    claimed: dict[tuple[int, int], str] = {}
    if not _FD_WALK and not hasattr(tarfile, "data_filter"):
        # The by-path write leans on filter="data", which 3.11.0-3.11.3 lack.
        raise die(
            f"Restoring {path.name} here needs Python 3.11.4 or newer.",
            fix="upgrade Python, or use the g.pyz or release binary   # nothing was written",
        )
    folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY) if _FD_WALK else -1
    try:
        try:
            with _tar_stream(path, codec, write=False) as archive:
                for info in archive:
                    reason = _vet_member(info, folder)
                    if reason is not None:
                        refused += 1
                        if reason == "member":
                            accounted_refused += 1
                        continue
                    identity = _extract_member(
                        archive,
                        info,
                        folder,
                        folder_fd,
                        claimed,
                        archive_name=path.name,
                        remote_target=remote_target,
                    )
                    if identity is not None:
                        claimed[identity] = info.name
                    written += 1
        except (tarfile.TarError, EOFError) as exc:
            raise die(
                f"{path.name} is truncated or corrupt: {exc}",
                fix="--version N restores an older recorded copy   # the remote copy is untouched",
            ) from exc
    finally:
        if folder_fd >= 0:
            os.close(folder_fd)
    if refused:
        noun = "member" if refused == 1 else "members"
        warn(f"Skipped {refused} unsafe or reserved {noun} in {path.name}")
    return written + accounted_refused


def archive_meta_of(meta: dict[str, object] | None) -> dict[str, object] | None:
    """The archive block from a tombstone, or None for a per-file remote.

    Absence of the key is the only archived-or-not signal in the tool: there is
    no remote listing anywhere, so the tombstone *is* the version index.
    """
    if not meta:
        return None
    raw = meta.get("archive")
    if not isinstance(raw, dict):
        return None
    fmt = raw.get("format")
    if fmt not in ARCHIVE_FORMATS:
        raise die(
            f"{TOMBSTONE_NAME} names an archive format this build cannot read: {fmt!r}",
            code=2,
            fix=f"{program()} verify   # then repair or remove the archive block",
        )
    return raw


def archive_versions(arch: dict[str, object] | None) -> list[dict[str, object]]:
    """The recorded objects for an archived folder, newest first."""
    if not arch:
        return []
    raw = arch.get("versions")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def _belongs_to_folder(name: str, prefix: str) -> bool:
    """True when a recorded object name starts this folder's permanent prefix."""
    return name.startswith((f"{prefix} ", f"{prefix}."))


def select_version(arch: dict[str, object], spec: str | None, prefix: str) -> dict[str, object]:
    """Pick a recorded version: the newest by default, else an index or a name.

    Without this, --keep would be storage with no way to read it back.
    """
    versions = archive_versions(arch)
    if not versions:
        raise die(
            f"{TOMBSTONE_NAME} records an archive but no versions of it.",
            fix=f"{program()} push P1",
        )

    def owned(entry: dict[str, object]) -> dict[str, object]:
        name = _mstr(entry, "name")
        if not _belongs_to_folder(name, prefix):
            raise die(
                f"{TOMBSTONE_NAME} records {name!r}, which does not belong to {prefix}.",
                code=2,
                fix=f"check {TOMBSTONE_NAME} before retrying",
            )
        return entry

    if spec is None:
        return owned(versions[0])
    wanted = spec.strip()
    if wanted.isdecimal():
        index = int(wanted)
        if 1 <= index <= len(versions):
            return owned(versions[index - 1])
    for entry in versions:
        if _mstr(entry, "name") == wanted:
            return owned(entry)
    listing = "\n".join(f"  {i}  {entry.get('name')}" for i, entry in enumerate(versions, 1))
    raise die(
        f"No such version: {wanted}\nRecorded versions, newest first:\n{listing}",
        code=2,
        fix=f"{program()} restore P1 --version 1",
    )


def _version_remotes(entry: dict[str, object], recorded_dirs: Sequence[str]) -> list[str]:
    """Where this one version actually landed.

    A version recorded before this distinction existed carries no ``remotes``
    key of its own; its location is assumed to be the folder's whole
    historical union, which is what pruning already assumed before there was
    a per-version record. A version this run created carries only the
    remotes it was actually copied to -- not every remote the folder has ever
    used, which is what let a push to a *second* remote prune the object off
    the *first*, one it had never touched.
    """
    if "remotes" in entry:
        return get_recorded_remotes(entry)
    return list(recorded_dirs)


def _already_deleted(said: str) -> bool:
    """True when a failed ``deletefile`` means the object was already gone.

    Covers rclone's "object not found" and "directory not found" wording
    across backends -- a surplus version pruning never pushed to is not a
    failure to clean up, it is already clean.
    """
    return "not found" in said.lower()


def _remote_parent(recorded_dir: str) -> str:
    """The directory a sibling object actually lands in, for "same remote" checks.

    ``remote_archive_object`` writes beside the folder's mirror path, not
    inside it, so two recorded dirs that differ only in their folder-name
    tail -- the before and after of a ``rename`` -- still put every version's
    object in one physical directory. Comparing the recorded dirs themselves
    would see a rename as a move to a remote the newer version never used,
    and leave the older version's entry stuck forever.
    """
    base = recorded_dir.rstrip("/")
    head, sep, _ = base.rpartition("/")
    return head if sep else base


def prune_versions(arch: dict[str, object], recorded_dirs: Sequence[str], keep: int, prefix: str) -> int:
    """Drop all but the newest ``keep`` objects. Returns how many went.

    Only names already recorded in ``versions`` are ever deleted, and a failed
    delete warns and keeps its entry for the next push, so nothing is dropped
    from the index for a copy that is still out there.

    A surplus version is deleted only from the remote dirs where the newest
    *surviving* version is also recorded -- dirs this run never touched for
    that version are left alone, and the version stays indexed under whatever
    locations still hold it. It drops out of ``versions`` entirely only once
    none remain.

    ``versions`` arrives newest-first from ``record_version`` and stays that
    way: survivors keep their order, and a surplus entry that is not fully
    removed goes back on the end. **Do not sort it by object name** --
    ``archive_object_name`` puts the *folder* name first, so one ``rename``
    inverts the index.
    """
    if keep <= 0:
        return 0
    versions = archive_versions(arch)
    surplus = versions[keep:]
    if not surplus:
        return 0

    survivors = list(versions[:keep])
    newest_remotes = _version_remotes(survivors[0], recorded_dirs)
    removed = 0
    held_back: list[dict[str, object]] = []
    for entry in surplus:
        name = _mstr(entry, "name")
        if not name:
            continue
        if not _belongs_to_folder(name, prefix):
            held_back.append(entry)
            continue
        entry_remotes = _version_remotes(entry, recorded_dirs)
        newest_parents = {_remote_parent(d) for d in newest_remotes}
        # Deduplicated: several recorded dirs can resolve to the same sibling
        # object (a rename leaves both the old and new path on record).
        attempt = [d for d in dict.fromkeys(entry_remotes) if _remote_parent(d) in newest_parents]
        deleted: list[str] = []
        for target_dir in attempt:
            target = remote_archive_object(target_dir, name)
            proc = external.run_rclone(["deletefile", target], capture_output=True)
            if proc.returncode == 0:
                deleted.append(target_dir)
                continue
            said = tail(proc, "rclone")
            if _already_deleted(said):
                deleted.append(target_dir)
                continue
            warn(f"Could not remove {target}:\n{said}")
        remaining = [d for d in entry_remotes if d not in deleted]
        if remaining:
            entry["remotes"] = remaining
            held_back.append(entry)
        else:
            removed += 1
    arch["versions"] = [*survivors, *held_back]
    return removed


def would_prune(
    existing: dict[str, object], dests: Sequence[str], recorded_dirs: Sequence[str], keep: int, prefix: str
) -> int:
    """How many copies a real push would remove, counted from the dry-run side.

    Pruning happens *after* the new version is recorded, and now only removes
    a surplus version from dirs the newest version actually reached, so the
    projection has to simulate that newest version too -- ``dests`` is where
    *this* run's copies would land, known before any of them actually happen.
    """
    if keep <= 0:
        return 0
    prior = existing.get("archive")
    versions = archive_versions(prior if isinstance(prior, dict) else None)
    incoming: dict[str, object] = {"remotes": list(dests)}
    surplus = [incoming, *versions][keep:]
    if not surplus:
        return 0
    newest_remotes = _version_remotes(incoming, recorded_dirs)
    removed = 0
    for entry in surplus:
        name = _mstr(entry, "name")
        if not name or not _belongs_to_folder(name, prefix):
            continue
        entry_remotes = _version_remotes(entry, recorded_dirs)
        newest_parents = {_remote_parent(d) for d in newest_remotes}
        if entry_remotes and all(_remote_parent(d) in newest_parents for d in entry_remotes):
            removed += 1
    return removed


def record_version(
    existing: dict[str, object], entry: dict[str, object], codec: str, keep: int
) -> dict[str, object]:
    """The archive block for a tombstone, with this push's version on the front.

    ``format`` is carried per version as well as on the block, so an entry
    written by an older codec is still readable after the default changes.
    """
    prior = existing.get("archive")
    name = _mstr(entry, "name")
    # The stamp has second resolution, so two pushes inside one second write the
    # same object name -- the second overwrote the first, so it gets one entry,
    # not two that a prune would read as a spare copy to delete.
    versions = [
        v for v in archive_versions(prior if isinstance(prior, dict) else None) if _mstr(v, "name") != name
    ]
    return {"format": codec, "keep": keep, "versions": [entry, *versions]}

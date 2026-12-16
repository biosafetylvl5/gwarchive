"""Where things are: the archive root, walking it, resolving prefixes, allocating numbers.

`resolve_prefix` is the single resolution entry point, and it treats ambiguity
as a failure rather than returning the first match. There is no index or
database anywhere in this tool -- the filesystem is the source of truth, so
allocation works by scanning every category including Old/.
"""

import os
import shlex
from collections.abc import Iterable
from pathlib import Path

from rich.text import Text

from gwarchive.naming import (
    CATEGORIES,
    MAX_NUMBER,
    MAX_SUBNUMBER,
    SUBFOLDER_RE,
    _reserved_path,
    folder_prefix,
    normalize_prefix,
)
from gwarchive.output import die, error, hint, program


def get_base_path() -> Path:
    base_path = os.environ.get("GWARCHIVE_BASE")
    if base_path:
        return Path(base_path)
    return Path.home() / "gwarchive"


def ensure_directory(path: Path) -> bool:
    """True if it created the directory.

    Silent on success by design -- commands own output, so one action prints
    one line -- but not on failure: this was the one filesystem call that
    raised straight through, so a read-only parent gave a traceback.
    ``is_dir`` rather than ``exists``, so a *file* at the path is a reported
    failure and not a silent "already there".
    """
    if path.is_dir():
        return False
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise die(f"Could not create {path}: {exc.strerror or exc}") from exc
    return True


def display(path: Path, base: Path) -> str:
    """Shortest unambiguous rendering of a path for human output."""
    try:
        relative = os.path.relpath(str(path), str(base))
    except ValueError:  # different drive on Windows
        relative = str(path)
    return str(path) if relative.startswith("..") else relative


def parts_below(path: Path, base: Path) -> tuple[str, ...] | None:
    """``path``'s components below the archive root, or None when it is not inside it.

    Matched by inode rather than by string. The cwd comes back from the OS
    physical and in on-disk case, while $GWARCHIVE_BASE may be a symlink or
    typed in another case, and either difference defeats ``relative_to``.
    One stat per ancestor, no listing: this runs on every directory change.
    """
    try:
        root = base.stat()
    except OSError:
        return None
    for ancestor in (path, *path.parents):
        try:
            if os.path.samestat(ancestor.stat(), root):
                return path.relative_to(ancestor).parts
        except OSError:
            continue
    return None


def category_dirs(base_path: Path, only: str | None = None) -> list[tuple[str, Path]]:
    names = [only] if only else list(CATEGORIES.values())
    return [(name, base_path / name) for name in names if (base_path / name).exists()]


def iter_archive_folders(base_path: Path, only: str | None = None) -> list[tuple[str, Path]]:
    """Every prefixed top-level folder, as (category name, path).

    Categories in declaration order, folders sorted by name within each.
    """
    return [
        (category, item)
        for category, cat_path in category_dirs(base_path, only)
        for item in sorted(cat_path.iterdir(), key=lambda p: p.name)
        if item.is_dir() and folder_prefix(item.name)
    ]


def find_folders_by_prefix(prefix: str, base_path: Path) -> list[Path]:
    """Every folder carrying this prefix, in any category.

    Prefixes are permanent and travel with the folder, so the category letter
    does not tell you which directory the folder currently lives in. Scanning
    all of them is what makes a moved folder findable.
    """
    return [item for _, item in iter_archive_folders(base_path) if folder_prefix(item.name) == prefix]


def resolve_prefix(prefix: str, base_path: Path, quiet: bool = False) -> Path | None:
    """Resolve a prefix to exactly one folder, or None.

    Ambiguity is a failure, not a coin flip -- picking the first ``iterdir()``
    match silently navigates people to the wrong folder.
    """
    normalized = normalize_prefix(prefix)
    if not normalized:
        if quiet:
            return None
        raise die(f"Not a valid prefix: {prefix}  (expected e.g. P1, P01 or P0001)", code=2)

    matches = find_folders_by_prefix(normalized, base_path)
    if not matches:
        if not quiet:
            error(f"No folder found with prefix {normalized}")
            hint(f"{program()} find {normalized}")
        return None
    if len(matches) > 1:
        if not quiet:
            listing = Text(f"Prefix {normalized} is ambiguous -- {len(matches)} folders share it:")
            for match in matches:
                listing.append(f"\n{display(match, base_path)}")
            error(listing)
            # Not `rename`: it resolves the same ambiguous prefix and fails
            # again, and it keeps the prefix, so it cannot tell the two apart.
            hint(f"{program()} verify")
        return None
    return matches[0]


def resolve_subfolder(prefix: str, base_path: Path) -> Path | None:
    """Resolve ``P1.1`` / ``p0001.01`` to exactly one subfolder, or None.

    The parent goes through ``resolve_prefix``, so a moved or oldified parent
    is found the same way, and its errors are reported the same way.
    """
    parent_text, _, sub_text = prefix.partition(".")
    if not (sub_text.isdigit() and len(sub_text) <= 2 and 1 <= int(sub_text) <= MAX_SUBNUMBER):
        raise die(f"Not a valid subfolder prefix: {prefix}  (expected e.g. P1.1 or P0001.01)", code=2)
    parent = resolve_prefix(parent_text, base_path)
    if parent is None:
        return None
    wanted = f"{normalize_prefix(parent_text)}.{int(sub_text):02d}"
    matches = sorted(
        item
        for item in parent.iterdir()
        if item.is_dir() and (m := SUBFOLDER_RE.match(item.name)) and f"{m[1]}.{m[2]}" == wanted
    )
    if not matches:
        error(f"No subfolder {wanted} in {parent.name}")
        hint(f"ls {shlex.quote(str(parent))}")
        return None
    if len(matches) > 1:
        error(f"Subfolder prefix {wanted} is ambiguous -- {len(matches)} subfolders share it")
        hint(f"{program()} verify")
        return None
    return matches[0]


def allocate_number(category: str, base_path: Path) -> int:
    """Return the next unissued number for a category.

    Scans every category directory, not just this one, because prefixes are
    permanent: a ``P`` folder that now lives in Archive still holds its number,
    and so does a retired one in ``Old/`` under its date-stamped name.
    """
    max_num = 0
    for _, item in iter_archive_folders(base_path):
        prefix = folder_prefix(item.name)
        if prefix and prefix[0] == category:
            max_num = max(max_num, int(prefix[1:]))
    if max_num >= MAX_NUMBER:
        raise die(
            f"Category {category} is full -- {MAX_NUMBER} is the highest number a 4-digit prefix can hold."
        )
    return max_num + 1


def allocate_subnumber(parent_folder: Path, parent_prefix: str) -> int:
    max_num = 0
    for item in parent_folder.iterdir():
        if not item.is_dir():
            continue
        match = SUBFOLDER_RE.match(item.name)
        if match and match.group(1) == parent_prefix:
            max_num = max(max_num, int(match.group(2)))
    if max_num >= MAX_SUBNUMBER:
        raise die(
            f"{parent_prefix} is full -- {MAX_SUBNUMBER} is the highest number "
            f"a 2-digit subfolder suffix can hold."
        )
    return max_num + 1


def same_entry(a: Path, b: Path) -> bool:
    """True when ``a`` and ``b`` name the same filesystem entry, by inode.

    Not a string comparison: a case-only or Unicode-normalisation-only
    difference compares unequal as text on a volume that folds them, and a
    missing path raises rather than answering, so there is no existence test
    to add before this.
    """
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def yield_prefix(own: Path, rivals: Iterable[Path]) -> bool:
    """Hand ``own``'s number back when another folder already carries it.

    Two shells scanning the tree in the same instant see the same next number
    and create different names with it -- neither mkdir notices, so both would
    hold a prefix that is meant to be unique and permanent. ANY rival with the
    same number is a clash, whichever name sorts first: comparing the names let
    the earlier one keep the number even though the later one was already on
    disk, and both folders stayed.

    The loser removes its own still-empty folder and the caller allocates
    again. When both sides see each other both hand the number back, so the
    caller sleeps before retrying rather than racing in lockstep.

    ``rivals`` are the folders carrying the same number, compared to ``own`` by
    inode: HFS+ stores names decomposed, so the folder create just made comes
    back from the scan spelled differently from the typed name, and a name
    comparison counted it as its own rival -- removed it, retried, and lost the
    same way until the retries ran out. Returns True when the caller should
    allocate again. Raises when the folder is no longer empty, because
    something already wrote into it: it is kept and reported.
    """
    clash = [other for other in rivals if not same_entry(other, own)]
    if not clash:
        return False
    try:
        os.rmdir(own)
    except OSError as exc:
        raise die(f"Prefix clash between {own} and {clash[0]}; kept {own}, which is not empty") from exc
    return True


def compute_folder_stats(folder: Path) -> tuple[int, int]:
    """Return total bytes and file count of folder, excluding metadata files."""
    total_size = 0
    file_count = 0
    if not folder.is_dir():
        return 0, 0
    for item in folder.rglob("*"):
        if item.is_file():
            if _reserved_path(item, folder):
                continue
            try:
                total_size += item.stat().st_size
                file_count += 1
            except OSError:
                continue
    return total_size, file_count


def require_archive(base_path: Path) -> None:
    if not base_path.exists():
        raise die(f"No archive at {base_path}", fix=f"{program()} init --path {shlex.quote(str(base_path))}")

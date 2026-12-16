"""Commands that relocate a folder: mv, rename, cp, oldify.

All four share resolve_destination(), which is why they agree about the five
destination forms and about what --force means. cp allocates a FRESH prefix:
a copy is a new thing. The other three carry the prefix along."""

import os
import shlex
import shutil
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer
from rich.text import Text

from gwarchive import clock
from gwarchive.agentconf import relocate_approval
from gwarchive.destination import (
    check_name,
    check_no_overwrite,
    check_not_nested,
    check_prefix_available,
    locate_source,
    resolve_destination,
    run_fs,
    warn_if_taken,
)
from gwarchive.naming import (
    _reserved_member,
    rename_preserving_prefix,
)
from gwarchive.options import (
    BasePath,
    DryRun,
    Force,
    SourceArg,
    app,
)
from gwarchive.output import (
    die,
    labelled_message,
    note,
    ok,
    program,
    warn,
)
from gwarchive.paths import (
    display,
    ensure_directory,
    resolve_prefix,
    resolve_subfolder,
    same_entry,
)
from gwarchive.tombstone import is_offloaded


def transfer_message(verb: str, source: Path, target: Path, base_path: Path) -> Text:
    """Two local paths, one per line."""
    return labelled_message(verb, [("from", display(source, base_path)), ("to", display(target, base_path))])


def _ignore_reserved(directory: str, names: list[str]) -> list[str]:
    """shutil.copytree's ignore hook: a copy is a new identity, so it must
    not inherit the source's tombstone -- carrying it along is what let
    pushing the copy delete the original's only remote backup.
    """
    return [name for name in names if _reserved_member(name)]


def _relocate(
    source: Path,
    target: Path,
    base_path: Path,
    *,
    force: bool,
    dry_run: bool,
    fix: str,
    would: str,
    done: str,
    op: str = "move",
) -> None:
    """Move one entry to target, which is the whole body of mv, rename and oldify.

    ``fix`` and the verbs come from the call site because the escape route and
    the wording differ per command; ``op`` only labels a filesystem failure.
    """
    same = same_entry(source, target)

    if dry_run:
        if not same:
            warn_if_taken(target, base_path, force)
        note(transfer_message(would, source, target, base_path))
        return

    if same:
        # A case-only or Unicode-normalisation-only rename: target is already
        # "taken", by the source itself. check_no_overwrite refuses a
        # same-entry target even under --force, so os.rename is what performs
        # that rename on a volume that folds them.
        run_fs(f"{op} {source.name}", os.rename, source, target)
    else:
        check_no_overwrite(target, base_path, force, source, fix=fix)
        ensure_directory(target.parent)
        run_fs(f"{op} {source.name}", shutil.move, str(source), str(target))

    # The record is keyed by path, so leaving it behind turns an approved
    # folder -- and a `revoked` one, which is a refusal -- into `absent`.
    # shortcut: keyed on the source as typed; a path typed in another case on
    # APFS misses the record (prefixes resolve to the on-disk spelling).
    # Canonicalise before the move if that is ever reported.
    ok(transfer_message(done, source, target, base_path))
    run_fs("carry its agent approval", relocate_approval, source, target)


@app.command()
def mv(
    source: SourceArg,
    destination: Annotated[
        str, typer.Argument(metavar="DESTINATION", help="See the five accepted forms below")
    ],
    rename: Annotated[str | None, typer.Option("--rename", help="New descriptor for the moved item")] = None,
    force: Force = False,
    dry_run: DryRun = False,
    *,
    base_path: BasePath,
) -> None:
    """Move files/folders while maintaining the GWArchive structure.

    DESTINATION accepts five forms:

    \b
      Archive  or  A    file the folder under that category
      P0001             move a file (or unprefixed folder) inside P0001
      P1.1              move it inside subfolder P0001.01
      ./some/path       move to a literal filesystem path
      Some New Name     rename in place (see also: the 'rename' command)

    The prefix is a permanent identifier and does not change when a folder
    moves between categories -- P0001 stays P0001 inside Archive/. Moving into
    Old also date-stamps the name.
    """
    source_path = locate_source(source, base_path)

    target = resolve_destination(source_path, destination, base_path, rename=rename)
    check_not_nested(source_path, target)
    check_prefix_available(target, base_path, source_path)

    _relocate(
        source_path,
        target,
        base_path,
        force=force,
        dry_run=dry_run,
        fix=f"{program()} mv {shlex.quote(source)} {shlex.quote(destination)} --force",
        would="Would move",
        done="Moved",
    )


@app.command()
def rename(
    prefix: Annotated[str, typer.Argument(help="Folder prefix (e.g., 'P0001', or 'P1.1' for a subfolder)")],
    name: Annotated[str, typer.Argument(help="New descriptor, without the prefix")],
    dry_run: DryRun = False,
    *,
    base_path: BasePath,
) -> None:
    """Give a folder a new name, keeping its permanent prefix."""
    check_name(name)

    folder = resolve_subfolder(prefix, base_path) if "." in prefix else resolve_prefix(prefix, base_path)
    if not folder:
        raise typer.Exit(1)

    target = folder.parent / rename_preserving_prefix(folder.name, name)
    if target == folder:
        note(f"Already named {display(folder, base_path)}")
        return

    _relocate(
        folder,
        target,
        base_path,
        force=False,
        dry_run=dry_run,
        fix=f"{program()} rename {prefix} {shlex.quote(name + ' 2')}",
        would="Would rename",
        done="Renamed",
        op="rename",
    )


@app.command()
def cp(
    source: SourceArg,
    destination: Annotated[str, typer.Argument(metavar="DESTINATION", help="Same forms as 'mv'")],
    rename: Annotated[str | None, typer.Option("--rename", help="New descriptor for the copied item")] = None,
    link: Annotated[bool, typer.Option("--link", help="Create a symbolic link instead of copying")] = False,
    force: Force = False,
    dry_run: DryRun = False,
    *,
    base_path: BasePath,
) -> None:
    """Copy files/folders while maintaining the GWArchive structure.

    DESTINATION takes the same five forms as 'mv'. One difference: copying into
    a category root allocates a *fresh* prefix, because the copy is a new thing
    and two folders cannot share a permanent identifier.
    """
    source_path = locate_source(source, base_path)

    target = resolve_destination(source_path, destination, base_path, rename=rename, fresh_number=True)
    check_not_nested(source_path, target)
    # The copy's own source, so the guard can tell a folder from a file: a file
    # carries no prefix into allocation and must never be refused for its name.
    # moving=False: the copy leaves the source where it is, so its number stays
    # taken and a target reusing it is the clash this refuses.
    check_prefix_available(target, base_path, source_path, moving=False)

    verb = "link" if link else "copy"
    if dry_run:
        if same_entry(source_path, target):
            warn(f"{display(target, base_path)} is {source_path.name} -- the real run would refuse this")
            return
        if not link and source_path.is_dir() and is_offloaded(source_path):
            warn(f"{source_path.name} is offloaded -- the real run would refuse this")
            return
        warn_if_taken(target, base_path, force)
        note(transfer_message(f"Would {verb}", source_path, target, base_path))
        return

    if not link and source_path.is_dir() and is_offloaded(source_path):
        raise die(
            f"{source_path.name} is offloaded -- there is nothing local to copy.",
            fix=f"{program()} restore {shlex.quote(source)}",
        )

    check_no_overwrite(
        target,
        base_path,
        force,
        source_path,
        fix=f"{program()} cp {shlex.quote(source)} {shlex.quote(destination)} --force",
    )
    ensure_directory(target.parent)

    if link:
        run_fs(f"link {source_path.name}", os.symlink, str(source_path.absolute()), str(target))
        ok(transfer_message("Linked", source_path, target, base_path))
    elif source_path.is_dir():
        run_fs(
            f"copy {source_path.name}",
            shutil.copytree,
            str(source_path),
            str(target),
            ignore=_ignore_reserved,
        )
        ok(transfer_message("Copied", source_path, target, base_path))
    else:
        run_fs(f"copy {source_path.name}", shutil.copy2, str(source_path), str(target))
        ok(transfer_message("Copied", source_path, target, base_path))


@app.command()
def oldify(
    source: Annotated[str, typer.Argument(help="Source folder to move to Old")],
    date: Annotated[str | None, typer.Option("--date", help="Date (YYYY-MM-DD), defaults to today")] = None,
    dry_run: DryRun = False,
    *,
    base_path: BasePath,
) -> None:
    """Move a folder to the Old category with proper date formatting."""

    if date:
        try:
            parsed = datetime.strptime(date, "%Y-%m-%d")
        except ValueError as exc:
            raise die(f"Invalid date format: {date}. Use YYYY-MM-DD.", code=2) from exc
        # strptime accepts unpadded dates like "2026-1-5"; normalising keeps
        # the folder name matching OLD_RE, which pads both fields to two
        # digits. Anything else makes the folder invisible to every scan.
        date = parsed.strftime("%Y-%m-%d")
    else:
        date = clock.today()

    source_path = locate_source(source, base_path)
    target = resolve_destination(source_path, "Old", base_path, date_override=date)
    check_not_nested(source_path, target)
    check_prefix_available(target, base_path, source_path)

    _relocate(
        source_path,
        target,
        base_path,
        force=False,
        dry_run=dry_run,
        fix=f"{program()} oldify {shlex.quote(source)} --date {date}   # a different date",
        would="Would move",
        done="Retired",
    )

"""The relocation verbs: mv, rename, cp, oldify -- and prefix permanence.

Fixtures live in conftest.py.
"""

import os
import shlex
from pathlib import Path

import pytest
import typer
from conftest import run, runner

from gwarchive import clock, naming, options, tombstone
from gwarchive.destination import check_not_nested


def _fs_is_case_insensitive(directory: Path) -> bool:
    """True when this filesystem folds case, the way APFS does by default."""
    probe = directory / "CaseProbeDir"
    probe.mkdir()
    try:
        return (directory / "caseprobedir").is_dir()
    finally:
        probe.rmdir()


def test_mv_into_a_missing_category_does_not_narrate(tmp_path: Path) -> None:
    """'Created directory: .../Old' used to leak from the helper."""
    base = tmp_path / "partial"
    (base / "Project" / "P0001 Alpha").mkdir(parents=True)
    result = run("mv", "P0001", "Old", "--path", base)
    assert result.exit_code == 0
    assert "Created directory" not in result.stdout


def test_errors_go_to_stderr_and_stdout_stays_clean(archive: Path) -> None:
    """Diagnostics used to land on stdout."""
    result = run("mv", "P9", "Archive", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert "Source not found" in result.stderr


def test_no_traceback_when_copying_onto_an_existing_folder(archive: Path) -> None:
    """This used to raise a raw FileExistsError.

    Unprefixed, in a literal folder: a prefixed source may not be buried inside
    another folder, and the prefix guard would refuse before copytree runs.
    """
    (archive / "Inbox").mkdir()
    (archive / "Shared" / "Inbox").mkdir(parents=True)
    result = run("cp", archive / "Inbox", "Shared/", "--path", archive)
    assert result.exit_code == 1
    assert "Traceback" not in (result.stderr + result.stdout)
    assert "already exists" in result.stderr
    assert (archive / "Inbox").is_dir()


def test_rename_command_exists_and_keeps_the_prefix(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    result = run("rename", "P1", "Renamed", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Project" / "P0001 Renamed").is_dir()


def test_mv_refuses_to_overwrite(archive: Path) -> None:
    # Unprefixed, deliberately: two folders sharing a prefix is unconstructible
    # under the permanent-identifier rule, so the prefix guard would fire first.
    (archive / "stray.txt").write_text("new")
    (archive / "Archive" / "stray.txt").write_text("old")
    result = run("mv", archive / "stray.txt", "Archive", "--path", archive)
    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert (archive / "Archive" / "stray.txt").read_text() == "old"
    assert (archive / "stray.txt").is_file()


def test_the_force_hint_is_a_command_that_runs_as_printed(archive: Path) -> None:
    """The hint is pasted into a shell, so a space in either argument must survive it.

    Interpolated raw, `mv my notes.txt` split the hint into two arguments and
    ran something else entirely.
    """
    (archive / "my notes.txt").write_text("new")
    (archive / "Inbox Two").mkdir()
    (archive / "Inbox Two" / "my notes.txt").write_text("old")
    source = archive / "my notes.txt"
    destination = archive / "Inbox Two"
    result = run("mv", source, destination, "--path", archive)
    assert result.exit_code == 1
    line = next(one for one in result.stderr.splitlines() if "--force" in one)
    command = line.split("try:", 1)[1].strip()
    assert shlex.quote(str(destination)) in line
    assert shlex.split(command) == ["gwarchive", "mv", str(source), str(destination), "--force"]


def test_mv_force_overwrites(archive: Path) -> None:
    (archive / "stray.txt").write_text("new")
    (archive / "Archive" / "stray.txt").write_text("old")
    result = run("mv", archive / "stray.txt", "Archive", "--force", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Archive" / "stray.txt").read_text() == "new"
    assert not (archive / "stray.txt").exists()


def test_mv_refuses_a_move_that_would_duplicate_a_prefix(archive: Path) -> None:
    """The collision is refused up front, not resolved by overwriting."""
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Archive" / "P0001 Impostor").mkdir()
    result = run("mv", archive / "Project" / "P0001 Alpha", "Archive", "--path", archive)
    assert result.exit_code == 1
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_mv_refuses_to_bury_a_folder_inside_another(archive: Path) -> None:
    """`mv P2 P1` used to nest P0002 Two inside P0001 One.

    Lookup and allocation scan only a category's own level, so the buried
    folder was invisible: the next create reissued P0002, `gcd P2` found only
    the new one, and moving the original back was refused as taken.
    """
    run("create", "P", "One", "--path", archive)
    run("create", "P", "Two", "--path", archive)
    for extra in ((), ("--dry-run",)):
        result = run("mv", "P2", "P1", *extra, "--path", archive)
        assert result.exit_code == 2
        assert "inside a folder, not a category" in result.stderr
    assert (archive / "Project" / "P0001 One").is_dir()
    assert (archive / "Project" / "P0002 Two").is_dir()
    assert run("create", "P", "Three", "--path", archive).exit_code == 0
    assert (archive / "Project" / "P0003 Three").is_dir()


def test_mv_dry_run_leaves_the_filesystem_alone(archive: Path) -> None:
    """Relative paths, not basenames. A move inside the archive changes where a
    folder is and not what it is called, so comparing `p.name` was blind to the
    one thing this test exists to catch: the real move produces an identical
    sorted list of names."""
    run("create", "P", "Alpha", "--path", archive)
    before = sorted(str(p.relative_to(archive)) for p in archive.rglob("*"))
    result = run("mv", "P1", "Archive", "--dry-run", "--path", archive)
    assert "Would move" in result.stdout
    assert sorted(str(p.relative_to(archive)) for p in archive.rglob("*")) == before


def test_mv_refuses_to_move_a_folder_into_itself(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    result = run("mv", "P1", "P1", "--path", archive)
    assert result.exit_code == 1


def test_quiet_still_reports_errors(archive: Path) -> None:
    result = runner.invoke(options.app, ["--quiet", "mv", "P9", "Archive", "--path", str(archive)])
    assert result.exit_code == 1
    assert "Source not found" in result.stderr


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("rename", "P1", "Renamed"), "Would rename"),
        (("cp", "P1", "A"), "Would copy"),
        (("oldify", "P1"), "Would move"),
    ],
)
def test_dry_run_output_keeps_the_shape_of_the_real_thing(
    archive: Path, folder: Path, args: tuple[str, ...], expected: str
) -> None:
    """AGENTS.md promises the same shape, differing only in the verb."""
    # The whole archive by relative path. Scoped to Project/ and compared by
    # basename, this saw neither the `cp P1 A` parametrization (which writes
    # into Archive/) nor a move, which changes a path and not a name.
    before = sorted(str(p.relative_to(archive)) for p in archive.rglob("*"))
    result = run(*args, "--dry-run", "--path", archive)
    assert result.exit_code == 0
    assert expected in result.stdout
    assert "from" in result.stdout and "to" in result.stdout
    assert sorted(str(p.relative_to(archive)) for p in archive.rglob("*")) == before


def test_oldify_honors_the_date_flag(archive: Path) -> None:
    """--date was validated and then ignored."""
    run("create", "P", "Beta", "--path", archive)
    result = run("oldify", "P1", "--date", "2020-01-01", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Old" / "2020-01-01-P0001-Beta").is_dir()


def test_oldify_rejects_a_bad_date(archive: Path) -> None:
    run("create", "P", "Beta", "--path", archive)
    result = run("oldify", "P1", "--date", "01/01/2020", "--path", archive)
    assert result.exit_code == 2
    assert "Invalid date format" in result.stderr


def test_cp_into_a_prefix_destination_is_refused(archive: Path, folder: Path) -> None:
    """'cp foo P0001' first created a literal ./P0001 directory; once that was
    fixed it buried the copy inside P0001, where no lookup or allocation scan
    could see it -- so M0001 could be issued again and the copy was unfindable.
    """
    run("create", "M", "Assets", "--path", archive)
    result = run("cp", "M1", "P1", "--path", archive)
    assert result.exit_code == 2
    assert "inside a folder, not a category" in result.stderr
    assert (archive / "Material" / "M0001 Assets").is_dir()
    assert not (folder / "M0001 Assets").exists()
    assert not (archive / "P0001").exists()


def test_a_trailing_slash_destination_stays_inside_the_archive(
    archive: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mv P1 Archive/` is what tab-completion produces, and it used to escape.

    The literal-path form resolved relative paths against the shell's cwd, so
    the folder was renamed to ./Archive: outside the archive, prefix and
    descriptor stripped from the name, invisible to every lookup, and its
    number free to be reissued. It reported a green "Moved".
    """
    run("create", "P", "Alpha", "--path", archive)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert run("mv", "P1", "Archive/", "--path", archive).exit_code == 0
    assert list(elsewhere.iterdir()) == []
    assert (archive / "Archive" / "P0001 Alpha").is_dir()


def test_a_descriptor_with_a_separator_that_drops_the_prefix_is_refused(
    archive: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REVIEW H8: this used to land the folder at <base>/Q1/Q2 Report, with its
    permanent P0001 prefix silently gone -- invisible to every lookup
    afterward, and its number free to be reissued. A literal path whose final
    component doesn't carry the source's prefix must be refused instead.
    """
    run("create", "P", "Alpha", "--path", archive)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    result = run("mv", "P1", "Q1/Q2 Report", "--path", archive)
    assert result.exit_code == 2
    assert "permanent prefix" in result.stderr
    assert list(elsewhere.iterdir()) == []
    assert not (archive / "Q1").exists()
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_an_unexpandable_home_is_a_message_not_a_traceback(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    result = run("mv", "P1", "~nosuchuser/x", "--path", archive)
    assert result.exit_code == 2
    assert "Traceback" not in result.stderr
    assert "no such user" in result.stderr


@pytest.mark.parametrize("destination", ["archive", "Archive", "a", "A"])
def test_a_category_destination_is_case_insensitive(destination: str, archive: Path) -> None:
    """`mv P1 archive` used to rename the folder to "archive", in place.

    The letter branch upper-cased its argument and the name branch compared
    exactly, so a lowercase category *name* fell past both and landed in the
    descriptor form -- reporting a move that never happened.
    """
    run("create", "P", "Alpha", "--path", archive)
    assert run("mv", "P1", destination, "--path", archive).exit_code == 0
    assert (archive / "Archive" / "P0001 Alpha").is_dir()
    assert not (archive / "Project" / "P0001 archive").exists()


def test_a_lowercase_old_still_retires(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    assert run("mv", "P1", "old", "--path", archive).exit_code == 0
    assert (archive / "Old" / f"{clock.today()}-P0001-Alpha").is_dir()
    assert not (archive / "Project" / "P0001 old").exists()


def test_mv_across_categories_keeps_the_prefix(archive: Path) -> None:
    """The headline bug: this used to produce two A0001 folders."""
    run("create", "A", "Existing Archive Item", "--path", archive)
    run("create", "P", "Alpha", "--path", archive)

    result = run("mv", "P1", "Archive", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Archive" / "P0001 Alpha").is_dir()

    prefixes = sorted(naming.folder_prefix(p.name) or "" for p in (archive / "Archive").iterdir())
    assert prefixes == ["A0001", "P0001"]


def test_cd_follows_a_folder_across_a_category_move(archive: Path) -> None:
    run("create", "A", "Existing Archive Item", "--path", archive)
    run("create", "P", "Alpha", "--path", archive)
    run("mv", "P1", "Archive", "--path", archive)

    moved = run("cd", "P1", "--path", archive)
    assert moved.stdout.strip().endswith("Archive/P0001 Alpha")

    original = run("cd", "A1", "--path", archive)
    assert original.stdout.strip().endswith("Archive/A0001 Existing Archive Item")


def test_create_does_not_reissue_a_retired_number(archive: Path) -> None:
    """The create command ignored Old/, so a retired number came back."""
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    run("oldify", "P2", "--date", "2020-01-01", "--path", archive)
    assert (archive / "Old" / "2020-01-01-P0002-Beta").is_dir()

    result = run("create", "P", "Gamma", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Project" / "P0003 Gamma").is_dir()
    assert not (archive / "Project" / "P0002 Gamma").exists()


def test_create_does_not_reissue_a_number_that_moved_away(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    run("mv", "P1", "Archive", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    assert (archive / "Project" / "P0002 Beta").is_dir()


# ---------------------------------------------------------------------------
# REVIEW C1 -- a target that is an ancestor of the source must never be
# deleted, and "", ".", ".." are not usable destinations.
# ---------------------------------------------------------------------------


def test_mv_force_into_the_current_directory_does_not_empty_it(archive: Path) -> None:
    """REVIEW C1: 'mv report.pdf . --force' used to rmtree the directory
    report.pdf itself lives in, taking every sibling file down with it.
    """
    (archive / "report.pdf").write_text("body")
    (archive / "other.txt").write_text("keep me")
    result = run("mv", archive / "report.pdf", ".", "--force", "--path", archive)
    assert result.exit_code == 2
    assert "--force" not in result.stderr
    assert (archive / "report.pdf").is_file()
    assert (archive / "other.txt").is_file()


@pytest.mark.parametrize("destination", ["", ".", "..", "  "])
def test_bare_dot_and_empty_descriptors_are_rejected(archive: Path, destination: str) -> None:
    """REVIEW C1: these descriptors resolve to an ancestor of the source, so
    they must be refused up front rather than reaching the delete path.
    """
    run("create", "P", "Alpha", "--path", archive)
    result = run("mv", "P1", destination, "--path", archive)
    assert result.exit_code == 2
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_check_not_nested_refuses_a_target_that_is_an_ancestor_of_the_source(tmp_path: Path) -> None:
    """REVIEW C1: only the 'target is inside source' direction was refused;
    the opposite direction -- target is an ancestor of source -- was not.
    """
    source = tmp_path / "dl" / "report.pdf"
    source.parent.mkdir()
    source.write_text("body")
    with pytest.raises(typer.Exit):
        check_not_nested(source, source.parent)


# ---------------------------------------------------------------------------
# REVIEW C2 -- identity by inode, not string: case-only and
# Unicode-normalisation-only variants must never be deleted.
# ---------------------------------------------------------------------------


def test_check_no_overwrite_never_deletes_a_samefile_target(archive: Path) -> None:
    """REVIEW C2: a symlink alias stands in for a case/Unicode-normalisation
    variant on a case-folding volume -- portable across filesystems, since a
    real case-insensitive alias only exists on some of them. Either way the
    target is the *same file* as the source by inode, so it must never be
    deleted, even under force, and 'copy onto itself' must refuse.
    """
    from gwarchive.destination import check_no_overwrite

    real = archive / "File.txt"
    real.write_text("body")
    alias = archive / "alias.txt"
    alias.symlink_to(real)

    with pytest.raises(typer.Exit):
        check_no_overwrite(alias, archive, force=True, source_path=real)
    assert real.is_file()
    assert real.read_text() == "body"


def test_mv_case_only_rename_succeeds_without_force(archive: Path, folder: Path) -> None:
    """REVIEW C2: on a case-folding volume, 'mv P1 alpha' used to be refused
    as 'destination already exists', and --force turned that refusal into
    rmtree-ing the very folder it was supposed to rename.
    """
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    result = run("mv", "P1", "alpha", "--path", archive)
    assert result.exit_code == 0
    names = [p.name for p in (archive / "Project").iterdir()]
    assert names == ["P0001 alpha"]
    assert (archive / "Project" / "P0001 alpha" / "doc.txt").read_text() == "body\n"


def test_rename_case_only_variant_succeeds(archive: Path, folder: Path) -> None:
    """REVIEW C2: same bug, reached through 'rename' instead of 'mv'."""
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    result = run("rename", "P1", "alpha", "--path", archive)
    assert result.exit_code == 0
    names = [p.name for p in (archive / "Project").iterdir()]
    assert names == ["P0001 alpha"]


def test_mv_into_a_lowercase_category_alias_does_not_delete_the_source(archive: Path, folder: Path) -> None:
    """REVIEW C2: 'mv P1 project/ --force' resolved 'project' to the real
    Project directory on a case-folding volume; the old string-based identity
    check missed that it was the source's own category and rmtree'd it,
    deleting the source along with it.
    """
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    result = run("mv", "P1", "project/", "--force", "--path", archive)
    assert result.exit_code != 0
    assert folder.is_dir()
    assert list((archive / "Project").iterdir()) != []


# ---------------------------------------------------------------------------
# REVIEW C4 -- cp must not inherit the source's tombstone, and must refuse to
# copy an offloaded folder.
# ---------------------------------------------------------------------------


def test_cp_skips_reserved_metadata_at_any_depth(archive: Path, sample: Path) -> None:
    """REVIEW C4: cp used to copy .gwarchive-offload.json along with everything
    else, so pushing the copy could delete the original's only remote backup.
    'sample' carries a nested .gwarchive-cache/ too, at depth -- the packer and
    rclone already skip reserved names at any depth; cp must match that.
    """
    tombstone.write_tombstone(sample, {"prefix": "P0001", "remotes": ["nas:archive/Project/P0001 Alpha"]})
    result = run("cp", "P1", "Archive", "--path", archive)
    assert result.exit_code == 0
    copies = list((archive / "Archive").iterdir())
    assert len(copies) == 1
    copy = copies[0]
    assert not (copy / naming.TOMBSTONE_NAME).exists()
    assert not (copy / ".gwarchive-cache").exists()
    assert (copy / "notes.txt").is_file()
    assert (copy / "sub" / "deep.bin").is_file()


def test_cp_refuses_an_offloaded_folder(archive: Path, folder: Path) -> None:
    """REVIEW C4: an offloaded folder carries no local bytes worth copying --
    cp must refuse rather than produce a tombstone-only "copy" reported as a
    green success.
    """
    tombstone.write_tombstone(
        folder, {"prefix": "P0001", "offloaded_at": "2026-09-11T00:00:00", "remotes": ["nas:archive"]}
    )
    result = run("cp", "P1", "Archive", "--path", archive)
    assert result.exit_code == 1
    assert "offloaded" in result.stderr
    assert list((archive / "Archive").iterdir()) == []


def test_cp_dry_run_on_an_offloaded_folder_does_not_predict_success(archive: Path, folder: Path) -> None:
    """REVIEW C4 / AGENTS.md: a dry run must not predict success the real run
    refuses.
    """
    tombstone.write_tombstone(folder, {"prefix": "P0001", "offloaded_at": "2026-09-11T00:00:00"})
    result = run("cp", "P1", "Archive", "--dry-run", "--path", archive)
    assert result.exit_code == 0
    assert "Would copy" not in result.stdout


# ---------------------------------------------------------------------------
# REVIEW H4 -- oldify --date must normalise to zero-padded YYYY-MM-DD.
# ---------------------------------------------------------------------------


def test_oldify_normalizes_an_unpadded_date(archive: Path) -> None:
    """REVIEW H4: '--date 2026-1-5' used to write the raw string into the
    name, producing 'Old/2026-1-5-P0001-Beta' -- a name OLD_RE does not
    match, so the folder becomes invisible to every scan, cd and restore.
    """
    run("create", "P", "Beta", "--path", archive)
    result = run("oldify", "P1", "--date", "2026-1-5", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Old" / "2026-01-05-P0001-Beta").is_dir()
    assert naming.folder_prefix("2026-01-05-P0001-Beta") == "P0001"


# ---------------------------------------------------------------------------
# REVIEW H8 -- literal-path destinations: a trailing separator must name an
# existing directory, a same-as-category path routes through the category
# branch, and a prefix must never be silently dropped.
# ---------------------------------------------------------------------------


def test_trailing_slash_into_a_nonexistent_directory_is_refused(archive: Path) -> None:
    """REVIEW H8: a mistyped category name -- 'mv P1 Arkive/' for Archive/ --
    used to rename the folder to that literal misspelling, outside every
    category, prefix and descriptor stripped, and report a green 'Moved'.
    """
    run("create", "P", "Alpha", "--path", archive)
    result = run("mv", "P1", "Arkive/", "--path", archive)
    assert result.exit_code == 2
    assert (archive / "Project" / "P0001 Alpha").is_dir()
    assert not (archive / "Arkive").exists()


def test_cp_into_a_category_via_trailing_slash_allocates_a_fresh_number(archive: Path) -> None:
    """REVIEW H8: 'cp P1 Archive/' -- what tab completion produces -- used to
    skip the category branch entirely, so it never allocated a new prefix and
    died with 'already taken' the moment a same-prefixed folder existed there.
    """
    run("create", "A", "Existing", "--path", archive)
    run("create", "P", "Alpha", "--path", archive)
    result = run("cp", "P1", "Archive/", "--path", archive)
    assert result.exit_code == 0
    prefixes = sorted(naming.folder_prefix(p.name) or "" for p in (archive / "Archive").iterdir())
    assert prefixes == ["A0001", "A0002"]


def test_mv_trailing_slash_into_old_applies_the_date_stamp(archive: Path) -> None:
    """REVIEW H8: 'mv P1 Old/' used to skip the date stamp entirely, since the
    literal-path branch never ran the category logic.
    """
    run("create", "P", "Beta", "--path", archive)
    result = run("mv", "P1", "Old/", "--path", archive)
    assert result.exit_code == 0
    assert (archive / "Old" / f"{clock.today()}-P0001-Beta").is_dir()


def test_cp_into_a_lowercase_category_alias_does_not_duplicate_the_prefix(archive: Path) -> None:
    """REVIEW H8: 'cp P1 archive/' (case mismatch on macOS) used to skip the
    prefix check entirely, leaving two P0001 folders -- because the literal
    path 'archive' compared unequal to the category name 'Archive' as text.
    """
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    run("create", "P", "Alpha", "--path", archive)
    result = run("cp", "P1", "archive/", "--path", archive)
    assert result.exit_code == 0
    prefixes = [naming.folder_prefix(p.name) for p in (archive / "Archive").iterdir()]
    assert prefixes == ["A0001"]
    assert naming.folder_prefix((archive / "Project" / "P0001 Alpha").name) == "P0001"


@pytest.mark.parametrize(
    "args",
    [
        ("rename", "P1", "x/y"),
        ("rename", "P1", "q\x1b[31m"),
        ("mv", "P1", "new\nname"),
        ("mv", "P1", "Archive", "--rename", "x/y"),
        ("mv", "P1", "./x\x07/P0001 z"),
        ("cp", "P1", "Archive", "--rename", "r\tn"),
        ("mv", "P1", "Archive", "--rename", "x/y", "--dry-run"),
    ],
)
def test_relocation_refuses_a_typed_name_that_is_not_one_printable_component(
    archive: Path, args: tuple[str, ...]
) -> None:
    """The same rule as create: `mv P1 Archive --rename x/y` made
    `Archive/P0001 x/` and moved the folder in as a bare, prefixless `y`.
    A dry run refuses it too, rather than predicting a success.
    """
    run("create", "P", "Alpha", "--path", archive)
    res = run(*args, "--path", archive)
    assert res.exit_code == 2
    assert [p.name for p in (archive / "Project").iterdir()] == ["P0001 Alpha"]
    assert list((archive / "Archive").iterdir()) == []


def test_rename_still_takes_brackets_unicode_and_emoji(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    name = "[final] 東京 👨\u200d👩\u200d👧 – v2"
    assert run("rename", "P1", name, "--path", archive).exit_code == 0
    assert (archive / "Project" / f"P0001 {name}").is_dir()


@pytest.mark.parametrize("verb", ["cp", "mv"])
def test_a_folder_can_leave_the_archive_for_a_path_outside_it(
    archive: Path, tmp_path: Path, verb: str
) -> None:
    """The bury guard only asked whether the target sat below a category, so a
    destination outside the archive counted as inside a folder: `cp P1 /Volumes/usb/`
    was refused for burying a prefix where no category, and no scan, exists.
    """
    run("create", "P", "Alpha", "--path", archive)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    result = run(verb, "P1", f"{outside}{os.sep}", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (outside / "P0001 Alpha").is_dir()
    if verb == "mv":
        assert not (archive / "Project" / "P0001 Alpha").exists()


def test_a_file_named_like_a_prefix_can_be_filed_into_a_subfolder(archive: Path, tmp_path: Path) -> None:
    """A file's name is not an identifier: `P0007 scan.pdf` holds no prefix in
    allocation, so refusing it as a buried folder made a scan named after a
    number impossible to file.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    subfolder = archive / "Project" / "P0001 Alpha" / "P0001.01 Notes"
    (tmp_path / "P0007 scan.pdf").write_text("scan")
    result = run("mv", tmp_path / "P0007 scan.pdf", subfolder, "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (subfolder / "P0007 scan.pdf").is_file()


def test_renaming_a_subfolder_keeps_its_own_number(archive: Path) -> None:
    """`mv` on a subfolder dropped `.01` as well as the parent prefix: the
    rewritten name matched neither folder regex, and the next mksub handed
    `.01` out a second time.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    assert run("mv", folder / "P0001.01 Notes", "Meeting notes", "--path", archive).exit_code == 0
    assert (folder / "P0001.01 Meeting notes").is_dir()
    run("mksub", "P1", "Second", "--path", archive)
    assert (folder / "P0001.02 Second").is_dir()


def test_a_copy_cannot_reuse_the_prefix_its_source_still_holds(archive: Path) -> None:
    """A copy leaves the source where it is, so the number is not free.

    `cp P1 Project/P0001 Copy` made a second P0001 and the source dropped out
    of every lookup: the guard had skipped the source as "the folder being
    moved", which is only true of mv.
    """
    run("create", "P", "Alpha", "--path", archive)
    target = archive / "Project" / "P0001 Copy"
    result = run("cp", "P1", target, "--path", archive)
    assert result.exit_code == 1
    assert "already taken" in result.stderr
    assert not target.exists()
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_copying_a_subfolder_allocates_a_new_subnumber(archive: Path) -> None:
    """`cp "P0001.01 Notes" Copy` made a second P0001.01: the fresh-number
    branch knew only top-level prefixes, so the copy reused the source's
    sub-number and verify then reported two .01 subfolders.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    result = run("cp", folder / "P0001.01 Notes", "Copy", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert sorted(p.name for p in folder.iterdir()) == ["P0001.01 Notes", "P0001.02 Copy"]
    assert run("verify", "--path", archive).exit_code == 0


@pytest.mark.parametrize("verb", ["mv", "cp"])
def test_the_bury_hint_names_the_source_it_would_file(archive: Path, tmp_path: Path, verb: str) -> None:
    """The hint interpolated the target's prefix, so an outside `P0002 Notes`
    was told to move whatever unrelated folder happened to hold P0002 -- and a
    copy was told to move the original it was copying, not the copy's source.
    """
    run("create", "P", "Beta", "--path", archive)
    run("create", "P", "Alpha", "--path", archive)
    outside = tmp_path / "outside" / "P0002 Notes"
    outside.mkdir(parents=True)
    result = run(verb, outside, archive / "Project" / "P0001 Beta", "--path", archive)
    assert result.exit_code == 2
    assert f"{verb} {shlex.quote(str(outside))} Archive" in result.stderr


@pytest.mark.parametrize("verb", ["mv", "cp"])
def test_dot_source_from_inside_a_folder_relocates_that_folder(
    archive: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    """`mv . Archive --force` from inside a folder used to resolve `.` to a
    Path whose `.name` is "", targeting the category directory itself and
    rmtree-ing it under --force.
    """
    run("create", "P", "Alpha", "--path", archive)
    monkeypatch.chdir(folder)
    result = run(verb, ".", "Archive", "--force", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (archive / "Archive").is_dir()
    assert (archive / "Project").is_dir()
    if verb == "mv":
        assert not folder.exists()
        assert (archive / "Archive" / "P0001 Alpha" / "doc.txt").is_file()
    else:
        assert folder.is_dir()
        assert (archive / "Archive" / "A0001 Alpha" / "doc.txt").is_file()


def test_a_failed_approval_relocation_reports_cleanly_after_the_move(archive: Path, folder: Path) -> None:
    """An unwritable approval store used to escape as a traceback after the
    folder moved, with no 'Moved' line at all.
    """
    run("create", "P", "Alpha", "--path", archive)
    state = Path(os.environ["XDG_STATE_HOME"]) / "gwarchive"
    state.mkdir(parents=True)
    store = state / "agent-approvals.json"
    store.write_text(f'{{"{folder.resolve()}": {{"digest": "x"}}}}\n')
    state.chmod(0o500)
    try:
        result = run("mv", "P1", "Archive", "--path", archive)
    finally:
        state.chmod(0o700)
    assert result.exit_code == 1
    assert "Traceback" not in (result.stderr + result.stdout)
    assert "Moved" in result.stdout
    assert "Could not carry its agent approval" in result.stderr
    assert (archive / "Archive" / "P0001 Alpha").is_dir()


def test_a_symlinked_base_still_refuses_to_bury_a_folder(
    archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With GWARCHIVE_BASE a symlink, string rel() called a real target
    outside the archive, so a prefixed folder was buried in another folder.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    link = tmp_path / "link"
    link.symlink_to(archive, target_is_directory=True)
    monkeypatch.setenv("GWARCHIVE_BASE", str(link))
    target = archive / "Project" / "P0002 Beta"
    result = run("mv", "P1", f"{target}{os.sep}")
    assert result.exit_code == 2
    assert "would sit inside a folder" in result.stderr
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_a_case_variant_base_still_refuses_moving_a_folder_into_itself(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A base typed in another case made resolve() text comparisons miss that
    the target was inside the source, and shutil.move nested it in itself.
    """
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    sub = folder / "sub"
    sub.mkdir()
    monkeypatch.setenv("GWARCHIVE_BASE", str(archive).upper())
    result = run("mv", "P1", f"{sub}{os.sep}")
    assert result.exit_code == 1
    assert "inside itself" in result.stderr
    assert not (sub / "P0001 Alpha").exists()
    assert folder.is_dir()


def test_a_case_variant_source_does_not_block_its_own_move(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source path typed in another case failed its own prefix guard with
    'already taken by' the folder being moved.
    """
    if not _fs_is_case_insensitive(archive):
        pytest.skip("requires a case-insensitive filesystem")
    run("create", "P", "Alpha", "--path", archive)
    folder = archive / "Project" / "P0001 Alpha"
    monkeypatch.setenv("GWARCHIVE_BASE", str(archive).upper())
    result = run("mv", str(folder), "Archive")
    assert result.exit_code == 0, result.stderr
    assert (archive / "Archive" / "P0001 Alpha").is_dir()
    assert not (archive / "Project" / "P0001 Alpha").exists()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("cp", "Notes", "P2"), "P0002.01 Notes"),
        (("mv", "Notes", "P2"), "P0002.01 Notes"),
        (("cp", "Notes", "P2", "--rename", "Renamed"), "P0002.01 Renamed"),
    ],
)
def test_a_subfolder_filed_into_another_folder_gets_its_prefix(
    archive: Path, args: tuple[str, ...], expected: str
) -> None:
    """A subfolder copied or moved into another folder kept the old parent's
    prefix, so verify flagged it as carrying another folder's prefix.
    """
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    sub = archive / "Project" / "P0001 Alpha" / "P0001.01 Notes"
    verb, _, destination, *rest = args
    result = run(verb, str(sub), destination, *rest, "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (archive / "Project" / "P0002 Beta" / expected).is_dir()
    assert run("verify", "--path", archive).exit_code == 0


def test_a_subfolder_without_a_descriptor_is_filed_without_a_trailing_space(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    sub = archive / "Project" / "P0001 Alpha" / "P0001.01"
    sub.mkdir()
    result = run("mv", str(sub), "P2", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert [p.name for p in (archive / "Project" / "P0002 Beta").iterdir()] == ["P0002.01"]


def test_the_bury_hint_is_omitted_when_the_source_is_already_in_a_category(
    archive: Path,
) -> None:
    """`mv A1 P2` hinted `mv '<archive>/Archive/A0001 Old1' Archive`, which
    then failed as 'Source and destination are the same'.
    """
    run("create", "A", "Old1", "--path", archive)
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    result = run("mv", "A1", "P2", "--path", archive)
    assert result.exit_code == 2
    assert "would sit inside a folder" in result.stderr
    assert "try:" not in result.stderr


@pytest.fixture
def notes(archive: Path) -> Path:
    """P0001 Alpha with subfolder P0001.01 Notes, and an empty P0002 Beta."""
    run("create", "P", "Alpha", "--path", archive)
    run("create", "P", "Beta", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    return archive / "Project" / "P0001 Alpha" / "P0001.01 Notes"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (("mv", "p1.1", "P2"), "P0002 Beta/P0002.01 Notes"),
        (("rename", "P0001.01", "Minutes"), "P0001 Alpha/P0001.01 Minutes"),
        (("cp", "P1.01", "Copy"), "P0001 Alpha/P0001.02 Copy"),
    ],
)
def test_a_subfolder_prefix_names_the_source(
    archive: Path, notes: Path, args: tuple[str, ...], expected: str
) -> None:
    result = run(*args, "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (archive / "Project" / expected).is_dir()
    assert run("verify", "--path", archive).exit_code == 0


def test_a_subfolder_prefix_names_the_destination(archive: Path, notes: Path, tmp_path: Path) -> None:
    (tmp_path / "scan.pdf").write_text("scan")
    result = run("mv", tmp_path / "scan.pdf", "p1.1", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert (notes / "scan.pdf").is_file()


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        (("mv", "P1.2", "P2"), 1, "No subfolder P0001.02 in P0001 Alpha"),
        (("mv", "P2", "P1.2"), 1, "No subfolder P0001.02 in P0001 Alpha"),
        (("mv", "P1.x", "P2"), 2, "Not a valid subfolder prefix"),
        (("mv", "notes.txt", "P2"), 1, "Source not found: notes.txt"),
        (("mv", "P2", "P1.1"), 2, "inside a folder, not a category"),
    ],
)
def test_a_subfolder_prefix_that_names_nothing_moves_nothing(
    archive: Path, notes: Path, args: tuple[str, ...], code: int, message: str
) -> None:
    result = run(*args, "--path", archive)
    assert result.exit_code == code
    assert message in result.stderr
    assert notes.is_dir()
    assert (archive / "Project" / "P0002 Beta").is_dir()

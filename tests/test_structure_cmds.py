"""The commands that make things: init, create, mksub.

Fixtures live in conftest.py.
"""

from pathlib import Path

import pytest
from conftest import run, runner

from gwarchive import options
from gwarchive.commands import structure


def test_bracketed_names_survive_the_create_message(archive: Path) -> None:
    result = run("create", "P", "[WIP] Thing", "--path", archive)
    assert "[WIP] Thing" in result.stdout


def test_create_emits_exactly_one_line(archive: Path) -> None:
    """Ensure_directory used to print alongside the command itself."""
    result = run("create", "P", "Alpha", "--path", archive)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "Created" in lines[0]


def test_paths_are_shown_relative_to_the_archive_root(archive: Path) -> None:
    result = run("create", "P", "Alpha", "--path", archive)
    assert "Project/P0001 Alpha" in result.stdout
    assert str(archive) not in result.stdout


def test_ambiguous_prefix_fails_instead_of_guessing(archive: Path, duplicates: None) -> None:
    """The first iterdir() match used to win, silently."""
    result = run("mksub", "A1", "Notes", "--path", archive)
    assert result.exit_code == 1
    assert "ambiguous" in result.stderr


def test_quiet_suppresses_success_output(archive: Path) -> None:
    result = runner.invoke(options.app, ["--quiet", "create", "P", "Alpha", "--path", str(archive)])
    assert result.exit_code == 0
    assert result.stdout.strip() == ""
    assert (archive / "Project" / "P0001 Alpha").is_dir()


def test_verbose_surfaces_detail_output(archive: Path) -> None:
    """detail() is invisible without --verbose, which nothing exercised."""
    quiet_run = run("init", "--path", archive)
    assert "exists" not in quiet_run.stdout
    loud = run("--verbose", "init", "--path", archive)
    assert "exists" in loud.stdout


def test_a_file_where_a_directory_belongs_is_a_message(archive: Path) -> None:
    """ensure_directory tested exists(), so a file there read as success."""
    (archive / "Project" / "P0001 Alpha").write_text("not a directory")
    result = run("mksub", "P1", "Notes", "--path", archive)
    assert result.exit_code == 1
    assert "Traceback" not in result.stderr


def test_allocate_number_refuses_to_overflow(archive: Path) -> None:
    (archive / "Project" / "P9999 Last").mkdir()
    result = run("create", "P", "One Too Many", "--path", archive)
    assert result.exit_code == 1
    assert "full" in result.stderr


def test_allocate_subnumber_refuses_to_overflow(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    (archive / "Project" / "P0001 Alpha" / "P0001.99 Last").mkdir()
    result = run("mksub", "P1", "One Too Many", "--path", archive)
    assert result.exit_code == 1
    assert "full" in result.stderr


def test_mksub_numbers_each_new_subfolder_in_sequence(archive: Path) -> None:
    """Always returning 1 would hand the second subfolder .01 again, so two
    siblings would claim one prefix.
    """
    run("create", "P", "Alpha", "--path", archive)
    parent = archive / "Project" / "P0001 Alpha"

    for name in ("Notes", "More", "Last"):
        assert run("mksub", "P1", name, "--path", archive).exit_code == 0

    assert sorted(p.name for p in parent.iterdir()) == [
        "P0001.01 Notes",
        "P0001.02 More",
        "P0001.03 Last",
    ]


def test_init_is_idempotent(archive: Path) -> None:
    result = run("init", "--path", archive)
    assert result.exit_code == 0
    assert "already initialized" in result.stdout


@pytest.mark.parametrize("name", ["a/b", "x\ny", "tab\there", "e\x1b[31mred", "bell\x07"])
def test_create_and_mksub_refuse_a_name_that_is_not_one_printable_component(archive: Path, name: str) -> None:
    """A newline put a folder past FOLDER_RE, so allocation stopped seeing its
    prefix and the next create reissued it; a slash made nested folders.
    Refused with exit 2 before anything is allocated.
    """
    res = run("create", "P", name, "--path", archive)
    assert res.exit_code == 2
    assert "\x1b" not in res.stderr and "\x07" not in res.stderr
    assert list((archive / "Project").iterdir()) == []

    run("create", "P", "Alpha", "--path", archive)
    res = run("mksub", "P1", name, "--path", archive)
    assert res.exit_code == 2
    assert list((archive / "Project" / "P0001 Alpha").iterdir()) == []


def test_a_newline_name_can_no_longer_reissue_a_prefix(archive: Path) -> None:
    run("create", "P", "x\ny", "--path", archive)
    run("create", "P", "Real", "--path", archive)
    assert [p.name for p in (archive / "Project").iterdir()] == ["P0001 Real"]


@pytest.mark.parametrize(
    ("name", "rival", "expected"),
    [
        # Zed already holds P0001 when Alpha arrives, so Alpha gives it back.
        # Sorting first bought nothing: comparing the two names let both keep
        # P0001, which is the duplicate prefix this guards against.
        ("Alpha", "Zed", ["P0001 Zed", "P0002 Alpha"]),
        # The mirror: Zed arrives second and lands on P0002. No empty P0001 Zed
        # is left behind, and no P0001 is shared.
        ("Zed", "Alpha", ["P0001 Alpha", "P0002 Zed"]),
    ],
)
def test_a_concurrent_create_cannot_leave_two_folders_on_one_number(
    archive: Path, monkeypatch: pytest.MonkeyPatch, name: str, rival: str, expected: list[str]
) -> None:
    """Two shells allocated P0001 at the same instant and both creations won,
    because the names differed. Whichever side sees the rival now gives the
    number back.
    """
    allocate = structure.allocate_number
    raced = [False]

    def racing_allocate(category: str, base_path: Path) -> int:
        number = allocate(category, base_path)
        if not raced[0]:
            raced[0] = True
            (base_path / "Project" / f"{category}{number:04d} {rival}").mkdir()
        return number

    monkeypatch.setattr(structure, "allocate_number", racing_allocate)

    assert run("create", "P", name, "--path", archive).exit_code == 0
    assert sorted(p.name for p in (archive / "Project").iterdir()) == expected


def test_a_concurrent_mksub_cannot_leave_two_subfolders_on_one_number(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same race one level down, where the rivals are the parent's children."""
    run("create", "P", "Alpha", "--path", archive)
    parent = archive / "Project" / "P0001 Alpha"
    allocate = structure.allocate_subnumber
    raced = [False]

    def racing_allocate(parent_folder: Path, parent_prefix: str) -> int:
        number = allocate(parent_folder, parent_prefix)
        if not raced[0]:
            raced[0] = True
            (parent_folder / f"{parent_prefix}.{number:02d} Alpha").mkdir()
        return number

    monkeypatch.setattr(structure, "allocate_subnumber", racing_allocate)

    assert run("mksub", "P1", "Zed", "--path", archive).exit_code == 0
    assert sorted(p.name for p in parent.iterdir()) == ["P0001.01 Alpha", "P0001.02 Zed"]


@pytest.mark.parametrize("name", ["", "   "])
def test_create_and_mksub_refuse_a_name_of_nothing(archive: Path, name: str) -> None:
    """`create P ""` made a folder called `P0002 `: the prefix with a trailing
    space where a name should be, which nothing displays and nothing can find.
    """
    res = run("create", "P", name, "--path", archive)
    assert res.exit_code == 2
    assert "is empty" in res.stderr
    assert list((archive / "Project").iterdir()) == []

    run("create", "P", "Alpha", "--path", archive)
    res = run("mksub", "P1", name, "--path", archive)
    assert res.exit_code == 2
    assert list((archive / "Project" / "P0001 Alpha").iterdir()) == []


def test_a_folder_spelled_differently_is_not_its_own_rival(
    archive: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HFS+ stores names decomposed, so the folder create had just made came
    back from the scan spelled differently from the typed name. The clash guard
    counted it as a rival, removed the still-empty folder, retried, and lost
    the same way five times: every accented create and mksub failed.
    """
    made: list[Path] = []

    def rival_under_another_spelling(prefix: str, base: Path) -> list[Path]:
        folder = base / "Project" / f"{prefix} Café"
        alias = base.parent / f"alias-{len(made)}"
        made.append(folder)
        alias.symlink_to(folder)
        return [alias]

    monkeypatch.setattr(structure, "find_folders_by_prefix", rival_under_another_spelling)

    result = run("create", "P", "Café", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert made[0].is_dir()


def test_the_ambiguous_prefix_hint_names_a_command_that_can_help(archive: Path, duplicates: None) -> None:
    """The hint was `rename A0001 "New name"`, which resolves the same
    ambiguous prefix and fails again -- and rename keeps the prefix, so it
    could never separate the two folders anyway.
    """
    result = run("mksub", "A1", "Notes", "--path", archive)
    assert result.exit_code == 1
    assert " verify" in result.stderr
    assert "rename" not in result.stderr

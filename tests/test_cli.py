"""Cross-cutting CLI behaviour: exit codes, --json, --quiet, --version.

Fixtures live in conftest.py.
"""

from pathlib import Path

import pytest
from conftest import run

import gwarchive
from gwarchive.commands import browse


def test_version_flag(archive: Path) -> None:
    result = run("--version")
    assert result.exit_code == 0
    assert result.stdout.strip() == f"gwarchive {gwarchive.__version__}"


def test_cd_keeps_stdout_clean_on_an_ambiguous_prefix(archive: Path, duplicates: None) -> None:
    """cd's STDOUT is substituted into a shell command, so a failure must not
    put anything there. stderr is not substituted, and the message belongs on
    it: every wrapper reads only the exit status, so without one a mistyped
    prefix is a prompt that comes back unchanged and says nothing."""
    result = run("cd", "A1", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert result.stderr.strip() != ""


def test_cd_reports_a_missing_prefix_on_stderr(archive: Path) -> None:
    result = run("cd", "P9", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert result.stderr.strip() != ""


def test_cd_names_the_prefix_it_normalised_to(archive: Path) -> None:
    """The short forms are the point of the feature and the thing that hides
    the miss: `p1` means P0001, and being told "no folder found with prefix
    p1" would leave you looking for the wrong name."""
    result = run("cd", "p1", "--path", archive)
    assert result.exit_code == 1
    assert "P0001" in result.stderr


@pytest.mark.parametrize("category", ["p", "P", "project", "Project"])
def test_cd_to_a_category_prints_its_directory(archive: Path, category: str) -> None:
    result = run("cd", category, "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == str((archive / "Project").absolute())


def test_cd_to_a_missing_category_keeps_stdout_clean(archive: Path) -> None:
    (archive / "Project").rmdir()
    result = run("cd", "p", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert "No Project directory" in result.stderr


@pytest.mark.parametrize("typed", ["p1.1", "P1.01", "p0001.1", "P0001.01"])
def test_cd_to_a_subfolder_prints_its_directory(archive: Path, typed: str) -> None:
    run("create", "P", "Alpha", "--path", archive)
    run("mksub", "P1", "Notes", "--path", archive)
    result = run("cd", typed, "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == str((archive / "Project" / "P0001 Alpha" / "P0001.01 Notes").absolute())


def test_cd_to_a_two_digit_subfolder(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    sub = archive / "Project" / "P0001 Alpha" / "P0001.82 Late"
    sub.mkdir()
    result = run("cd", "p1.82", "--path", archive)
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == str(sub.absolute())


def test_cd_to_a_missing_subfolder_keeps_stdout_clean(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    result = run("cd", "p1.2", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert "P0001.02" in result.stderr


def test_cd_refuses_a_subfolder_number_two_folders_share(archive: Path) -> None:
    run("create", "P", "Alpha", "--path", archive)
    for name in ("P0001.01 A", "P0001.01 B"):
        (archive / "Project" / "P0001 Alpha" / name).mkdir()
    result = run("cd", "p1.1", "--path", archive)
    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    assert "ambiguous" in result.stderr


@pytest.mark.parametrize("typed", ["p1.", "p1.x", "p1.0", "p1.100", "q1.1"])
def test_cd_to_a_malformed_subfolder_is_invalid_input(archive: Path, typed: str) -> None:
    result = run("cd", typed, "--path", archive)
    assert result.exit_code == 2
    assert result.stdout.strip() == ""


def test_list_function_is_not_named_list() -> None:
    """The command function used to shadow the builtin."""
    # The name is the whole contract. The previous first line read as "is not
    # the builtin list" but meant "is not a class", which is true of every
    # function and said nothing about shadowing.
    assert browse.list_folders.__name__ == "list_folders"


@pytest.mark.parametrize(
    "args",
    [
        ("rename", "Q1", "x"),
        ("mksub", "Q1", "x"),
        ("cd", "Q1"),
    ],
)
def test_an_invalid_prefix_is_invalid_input(archive: Path, args: tuple[str, ...]) -> None:
    """'Not a valid prefix' exited 1, though AGENTS.md says invalid input
    exits 2; the shell wrapper only checks for a non-zero status.
    """
    result = run(*args, "--path", archive)
    assert result.exit_code == 2
    assert "Not a valid prefix" in result.stderr
    assert result.stdout.strip() == ""

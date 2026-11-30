"""Cross-cutting CLI behaviour: exit codes, --json, --quiet, --version.

Fixtures live in conftest.py.
"""

from pathlib import Path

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


def test_list_function_is_not_named_list() -> None:
    """The command function used to shadow the builtin."""
    # The name is the whole contract. The previous first line read as "is not
    # the builtin list" but meant "is not a class", which is true of every
    # function and said nothing about shadowing.
    assert browse.list_folders.__name__ == "list_folders"

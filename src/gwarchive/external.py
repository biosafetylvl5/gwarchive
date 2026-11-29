"""Everything that leaves this process: rclone, zstd, pokeget, the agent, and remote targets.

One monkeypatchable function per external tool, and `grep -c subprocess` over
this package equals 1. That is the invariant -- three files would be three
chances to spawn a process somewhere else.

This is a SEAM module (with `clock` and `tarball`). Callers import the MODULE
and write `external.run_rclone(...)`; a from-import binds the real function at
import time and the test double then has nothing to reach. Calls WITHIN this
module are exempt and need no change: `rclone_or_die` resolves `run_rclone`
through this module's own globals at call time, so a patch is picked up no
matter who called it.

Remote-target validation lives here too, next to the binary it protects you
from. rclone honours a colon only in the FIRST path segment, so `unraid` and
`backup/nas:` are ordinary local directories to it -- `push --remote unraid`
once copied 48 MB into ./unraid/ beside the shell's cwd and still printed a
green "Pushed".
"""

import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from gwarchive.naming import TOMBSTONE_NAME
from gwarchive.output import die, program, spinner

# What the per-file rclone mirror must leave behind, so it carries the same set
# as the tar member filter. Without the second pattern a --no-compress push
# uploaded the .gwarchive-* namespace that the compressed path never packs.
RCLONE_EXCLUDES = ["--exclude", TOMBSTONE_NAME, "--exclude", ".gwarchive-*"]


def is_remote_target(value: str) -> bool:
    """True when rclone reads this as remote storage rather than as a directory.

    rclone honours a colon only in the first path segment: ``nas:archive``, a
    bare ``nas:`` and the ``:sftp,host=x:`` connection-string form are remotes,
    while ``backup/nas:`` and ``~/nas:`` are ordinary directory names -- rclone
    does not expand ``~`` either. An absolute path is a remote target for our
    purposes, because ``/Volumes/Backup`` is a local target somebody meant.
    """
    stripped = value.strip()
    head, colon, _ = stripped.partition(":")
    return stripped.startswith("/") or bool(colon and "/" not in head)


def validate_remote_target(target: str, source: str = "--remote", command: str = "push") -> str:
    """Refuse a remote that rclone would quietly read as a local directory.

    Without a colon in its first segment ``unraid`` is an ordinary relative
    directory name, so a push lands in ./unraid/ beside wherever g was run and
    still reports success. That has happened; hence this guard.
    """
    value = target.strip()
    if is_remote_target(value):
        return value
    suggestion = f"{program()} {command} P1 --remote {value}:" if value and "/" not in value else None
    raise die(
        f"{value or '(empty)'} is not a remote target ({source}).\n"
        "rclone only reads an argument as a remote when a colon comes before the first slash,"
        " so this would read or write a local directory instead of remote storage.",
        code=2,
        fix=suggestion or f"{program()} {command} P1 --remote nas:archive",
    )


def get_remotes(remotes: Sequence[str] | None = None, command: str = "push") -> list[str]:
    """Resolve remote target(s) from CLI options or $GWARCHIVE_REMOTE."""
    if remotes:
        return [validate_remote_target(r, command=command) for r in remotes]
    env_remote = os.environ.get("GWARCHIVE_REMOTE")
    if env_remote and env_remote.strip():
        return [validate_remote_target(env_remote, "$GWARCHIVE_REMOTE", command)]
    raise die(
        "No remote specified.\nPass --remote, or set $GWARCHIVE_REMOTE once in your shell profile.",
        code=2,
        fix=f"{program()} {command} P1 --remote nas:archive",
    )


def remote_root_of(target: str) -> str:
    """The rclone remote name a full target path lives on, e.g. ``nas:``."""
    return target.split(":", 1)[0] + ":" if ":" in target else target


def remote_folder_target(remote_root: str, category: str, folder_name: str) -> str:
    clean_root = remote_root.rstrip("/")
    sep = "" if clean_root.endswith(":") else "/"
    return f"{clean_root}{sep}{category}/{folder_name}"


def run_rclone(
    args: Sequence[str],
    *,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """The single boundary between g and rclone.

    One monkeypatchable function per external tool, so tests can assert args
    without the binary; ``run_zstd`` and ``run_pokeget`` are the other two.
    """
    cmd = ["rclone", *args]
    try:
        return subprocess.run(
            cmd,
            text=True,
            capture_output=capture_output,
            check=False,
        )
    except FileNotFoundError as exc:
        raise die(
            "rclone is not on your PATH.",
            fix="brew install rclone   # or see https://rclone.org/install/",
        ) from exc


def rclone_tail(proc: subprocess.CompletedProcess[str], limit: int = 4) -> str:
    """The last few things rclone actually said, or failing that its exit code."""
    raw = (proc.stderr or proc.stdout or "").strip()
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return f"rclone exited with code {proc.returncode}"
    return "\n".join(lines[-limit:])


def rclone_or_die(
    args: Sequence[str],
    description: str,
    *,
    capture_output: bool = False,
    status: str | None = None,
    fix: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run rclone and fail with an informative message if nonzero.

    ``status`` draws a spinner for the duration, but only on a real terminal --
    piped output and --json stay byte-identical to a run without one.
    """
    with spinner(status):
        proc = run_rclone(args, capture_output=capture_output)
    if proc.returncode != 0:
        raise die(f"Could not {description}:\n{rclone_tail(proc)}", fix=fix)
    return proc


def run_zstd(
    args: Sequence[str],
    *,
    stdin: int | None = None,
    stdout: int | None = None,
) -> subprocess.Popen[bytes]:
    """The boundary to zstd. A ``Popen``, because the archive is piped
    through it and never buffered whole."""
    cmd = ["zstd", *args]
    try:
        return subprocess.Popen(cmd, stdin=stdin, stdout=stdout)
    except FileNotFoundError as exc:
        raise die(
            "zstd is not on your PATH.",
            fix="brew install zstd   # or GWARCHIVE_CODEC=gzip to use the stdlib codec",
        ) from exc


def run_pokeget(args: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    """The boundary to pokeget.

    None when it is not installed: the greeting runs at shell startup, so a
    missing binary has to degrade silently rather than die.
    """
    try:
        return subprocess.run(["pokeget", *args], text=True, check=False)
    except FileNotFoundError:
        return None


def run_agent(
    argv: Sequence[str],
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    replace_process: bool = True,
) -> int:
    """Launch a configured agent. The last thing this process does, by default.

    ``replace_process`` uses ``os.execvpe``, so the agent inherits the terminal
    outright: tty, signals, job control and exit status, with nothing of ours
    left in the middle to garble them. Nothing after the call runs -- which is
    why every check `g agent` makes has to happen before it, and why `--json`
    resolves without launching rather than writing a receipt that could never
    be printed.

    A caller that must keep running passes ``replace_process=False`` and gets
    the exit code back. A profile sets that with ``exec = false``; the default
    is exec, because an agent is an interactive program, not a subcommand.

    ``env`` ADDS to the inherited environment rather than replacing it. An
    agent needs HOME, PATH and a terminal description to be usable at all, and
    deciding what a command may see is the job of the command -- `omp-sandboxed`
    does exactly that -- not of the thing that starts it.
    """
    environ = {**os.environ, **(env or {})}
    command = list(argv)
    if not command:  # pragma: no cover -- build_argv cannot produce one
        raise die("the resolved profile produced an empty command")
    try:
        # if/else, not a fall-through. `os.execvpe` is NoReturn, so a bare
        # statement followed by the subprocess call reads fine and cannot be
        # guarded -- mypy's warn_unreachable rejects any line after it. The
        # else makes a double launch structurally impossible instead, which
        # matters because the failure is silent: a stand-in that returns
        # rather than exec'ing sends the same command straight into
        # subprocess.run, and the suite really did start an agent that way.
        if replace_process:
            if cwd is not None:
                os.chdir(cwd)
            os.execvpe(command[0], command, environ)
        else:
            return subprocess.run(command, cwd=cwd, env=environ, check=False).returncode
    except FileNotFoundError as exc:
        # cwd is checked first: a missing folder also raises FileNotFoundError
        # here, and reporting that as "not on your PATH" sends you hunting for
        # the wrong thing.
        if cwd is not None and not Path(cwd).is_dir():
            raise die(f"{cwd} is not a directory") from exc
        raise die(
            f"{command[0]} is not on your PATH.",
            fix=f"install it, or point the profile's 'command' at it: {program()} agent --show",
        ) from exc
    except OSError as exc:
        raise die(f"could not start {command[0]}: {exc}") from exc

"""Everything that leaves this process: rclone, zstd, pokeget, git, the agent, and remote targets.

One monkeypatchable function per external tool, and `grep -c subprocess` over
this package equals 1. That is the invariant -- three files would be three
chances to spawn a process somewhere else.

This is a SEAM module (with `clock`, `tarball` and `forge`). Callers import the MODULE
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
import shlex
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from gwarchive.naming import RESERVED_PREFIX, TOMBSTONE_NAME
from gwarchive.output import die, program, spinner

# What the per-file rclone mirror must leave behind, so it carries the same set
# as the tar member filter. Without the second pattern a --no-compress push
# uploaded the .gwarchive-* namespace that the compressed path never packs.
# rclone's `*` stops at `/`, so `.gwarchive-*` alone excluded a file of that name
# but still uploaded the CONTENTS of a `.gwarchive-cache/` directory; the `/**`
# pattern is what prunes the directory.
#
# `--ignore-case` is rclone's default being wrong for these filesystems rather
# than a preference: filters match case-sensitively, an APFS volume does not, so
# a `.GWARCHIVE-cache/` travelled while the tar path dropped the very same file.
# It applies to every rule in the invocation, and these excludes are the only
# filters we ever hand rclone.
RCLONE_EXCLUDES = [
    "--ignore-case",
    "--exclude",
    TOMBSTONE_NAME,
    "--exclude",
    f"{RESERVED_PREFIX}*",
    "--exclude",
    f"{RESERVED_PREFIX}*/**",
]

# rclone reads these RCLONE_* environment variables as defaults for flags.
# Filter and skip settings make a copy upload nothing while still exiting 0,
# and offload then deletes the originals; DRY_RUN makes every upload a no-op
# the same way. Credentials and unrelated settings pass through untouched.
RCLONE_ENV_STRIP = frozenset(
    {
        "RCLONE_DRY_RUN",
        "RCLONE_INCLUDE",
        "RCLONE_INCLUDE_FROM",
        "RCLONE_EXCLUDE",
        "RCLONE_EXCLUDE_FROM",
        "RCLONE_EXCLUDE_IF_PRESENT",
        "RCLONE_FILTER",
        "RCLONE_FILTER_FROM",
        "RCLONE_FILES_FROM",
        "RCLONE_FILES_FROM_RAW",
        "RCLONE_FILES_FROM0",
        "RCLONE_MIN_AGE",
        "RCLONE_MIN_SIZE",
        "RCLONE_MAX_AGE",
        "RCLONE_MAX_SIZE",
        "RCLONE_MAX_DEPTH",
        "RCLONE_IGNORE_EXISTING",
        "RCLONE_UPDATE",
        "RCLONE_SIZE_ONLY",
        # A file already in the compare dir, or under a mount, is skipped too.
        "RCLONE_COMPARE_DEST",
        "RCLONE_LOCAL_ONE_FILE_SYSTEM",
    }
)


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


def _local_path(target: str) -> Path | None:
    """The on-disk path this target names, or None when it is remote storage.

    ``:local:/path`` and ``:local,param=value:/path`` are rclone's
    connection-string spelling of the local backend; the path is what follows
    the closing colon. A relative one is resolved by rclone against the
    process's cwd, so it is resolved here the same way -- from inside the
    archive, ``:local:.`` names the archive itself.
    """
    value = target
    if value.startswith(":"):
        backend, sep, rest = value[1:].partition(":")
        if not sep or backend.split(",", 1)[0] != "local":
            return None
        value = rest
    elif not value.startswith("/"):
        return None
    return Path(os.path.abspath(value))


def refuse_archive_remote(remotes: Sequence[str], base_path: Path, command: str) -> None:
    """Refuse a remote whose path is the archive root, or inside it.

    ``offload P1 --remote "$GWARCHIVE_BASE"`` builds the destination out of the
    archive's own category and folder name, so it IS the source folder: rclone
    prints "Nothing to do" and exits 0, and offload goes on to delete every
    local file it never copied anywhere. A remote inside the archive nests the
    copy under the folder it is copying, which the delete step then reports as
    leftovers forever.
    """
    root = base_path.resolve()
    root_exists = root.exists()
    for remote in remotes:
        path = _local_path(remote)
        if path is None:
            continue
        probe: Path | None = path
        while probe is not None:
            # samefile, not a text compare: APFS is case-insensitive, so
            # `--remote` in another casing IS the archive root while resolve()
            # hands the spelling it was given straight back. Walking the
            # ancestors covers "inside it" too -- the root is one of them.
            if root_exists and probe.exists() and os.path.samefile(probe, root):
                raise die(
                    f"{remote} is the archive itself, or inside it, and cannot be the {command} destination.",
                    code=2,
                    fix=f"{program()} {command} P1 --remote nas:archive",
                )
            probe = None if probe == probe.parent else probe.parent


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
    without the binary; ``run_zstd``, ``run_pokeget``, ``run_git`` and
    ``run_agent`` are the others.
    """
    # Flags, so they beat $RCLONE_PROGRESS and $RCLONE_DRY_RUN: --json and
    # --dry-run output must stay parseable, and offload must never delete
    # local files after an upload the environment turned into a no-op.
    cmd = ["rclone", "--progress=false", "--dry-run=false", *args]
    env = {name: value for name, value in os.environ.items() if name not in RCLONE_ENV_STRIP}
    try:
        return subprocess.run(
            cmd,
            text=True,
            capture_output=capture_output,
            env=env,
            check=False,
        )
    except FileNotFoundError as exc:
        raise die(
            "rclone is not on your PATH.",
            fix="brew install rclone   # or see https://rclone.org/install/",
        ) from exc


def tail(proc: subprocess.CompletedProcess[str], tool: str, limit: int = 4) -> str:
    """The last few things the tool actually said, or failing that its exit code."""
    raw = (proc.stderr or proc.stdout or "").strip()
    lines = [line.rstrip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return f"{tool} exited with code {proc.returncode}"
    return "\n".join(lines[-limit:])


def rclone_or_die(
    args: Sequence[str],
    description: str,
    *,
    status: str | None = None,
    fix: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run rclone and fail with an informative message if nonzero.

    ``status`` draws a spinner for the duration, but only on a real terminal --
    piped output and --json stay byte-identical to a run without one.
    """
    with spinner(status):
        proc = run_rclone(args)
    if proc.returncode != 0:
        raise die(f"Could not {description}:\n{tail(proc, 'rclone')}", fix=fix)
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


# Passed to every git command, so nothing writes into a .git outside the plan's
# control: a detached auto-gc still repacking while rclone copies .git (and
# after offload's manifest was taken), an fsmonitor daemon writing cookies for
# as long as it lives, a user hook run by `add -A` against a temporary index.
GIT_SAFETY = [
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    # An empty value RESETS the helper list, so a repository cannot name a
    # program to run for credentials. We never want a helper here anyway: the
    # Gitea token comes from the configured command, and a prompt is already
    # off.
    "-c",
    "credential.helper=",
    # The same program a helper would be, by another name, and prompts off does
    # not stop it: a 401 from an https remote is enough, dry run included.
    "-c",
    "core.askPass=",
    # `ext::` is a transport whose URL IS a command line. Nothing here uses
    # it, and a URL can come from the repository's own remotes.
    "-c",
    "protocol.ext.allow=never",
    # git:// likewise runs core.gitProxy, which no `-c core.gitProxy=` value
    # overrides and which an insteadOf rewrite is enough to reach. No Gitea
    # push URL is git://, so refusing the transport is the lever that works.
    "-c",
    "protocol.git.allow=never",
]


def _run_bounded(
    cmd: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    timeout: float | None,
    input_text: str | None,
) -> subprocess.CompletedProcess[str]:
    """Run cmd in its own process group; on a timeout, kill the whole group.

    ``subprocess.run(timeout=)`` kills only the direct child. git's ssh,
    git-remote-https and credential helpers are grandchildren holding the
    captured pipes open, so ``run`` then blocks in its second ``communicate()``
    on exactly the stalled connection the timeout exists for.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Git prints config values and paths as the bytes it holds. A value
        # that is not UTF-8 -- an old repository, a hand-edited config --
        # raised UnicodeDecodeError out of communicate() and crashed every
        # command that discovered repositories.
        errors="surrogateescape",
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (AttributeError, OSError):  # Windows has neither killpg nor SIGKILL
            proc.kill()
        out, err = proc.communicate()
        return subprocess.CompletedProcess(
            cmd, -9, out or "", f"{cmd[0]} timed out after {timeout:g} seconds"
        )
    return subprocess.CompletedProcess(cmd, proc.returncode, out or "", err or "")


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """The boundary to git. Never raises for git's own failures.

    ``timeout`` is a total limit, for commands that talk to a server and have
    no business taking long (``ls-remote``). Pushes pass None and carry a
    stall limit in their own ``-c`` options instead; local commands pass None,
    since they cannot stall on a network and a total limit would only fail
    ``--wip`` on a large working tree. A timeout comes back as an ordinary
    failed result, so callers have one failure path.

    stdin is closed and prompts are off: an unattended run fails with a
    message rather than waiting for a password nobody will type.
    """
    full_env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        # Read-only commands such as `git status` otherwise refresh and
        # rewrite .git/index, which is a write into the user's repository.
        "GIT_OPTIONAL_LOCKS": "0",
        **(env or {}),
    }
    cmd = ["git", *GIT_SAFETY, *args]
    try:
        return _run_bounded(cmd, cwd=cwd, env=full_env, timeout=timeout, input_text=input_text)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", "git is not on your PATH")


def read_gitea_token(command: str, timeout: float) -> str | None:
    """Run $GWARCHIVE_GITEA_TOKEN_CMD and return its stdout, or None.

    Split with shlex and run without a shell. Its output is never shown:
    on failure the caller names the variable, not what the command printed.
    Not a seam -- tests use a real ``printf``.
    """
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if not argv:
        return None
    try:
        proc = _run_bounded(argv, cwd=None, env=os.environ, timeout=timeout, input_text=None)
    except OSError:
        return None
    token = proc.stdout.strip()
    return token if proc.returncode == 0 and token else None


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

"""agent: launch a configured agent in a folder.

The unit is a FOLDER, not a directory. A selector resolves one the way every
other command's does, and an omitted selector means the archive folder the cwd
sits in -- so running this three levels down inside a project still means that
project. Anything else would make the grant depend on where you happened to be
standing, which is the opposite of the point.

Everything this command can refuse happens before anything is launched,
because launching replaces this process and nothing afterwards runs. The order
is deliberate and cheapest-first: a folder that is offloaded is a wasted
session, and an unapproved config is a question for a human, so neither should
wait behind resolving a profile.
"""

# Deliberate misspellings of real flags live in this file; scoped so the
# shared dictionary keeps flagging them everywhere else.
# cspell:ignore dryrun approv

import os
import shlex
import shutil
import textwrap
from dataclasses import dataclass
from pathlib import Path

import typer
from rich.text import Text

from gwarchive import agentconf, external, output
from gwarchive.agentconf import ACCESS_NAME, USER_CONFIG_NAME, ConfigError
from gwarchive.naming import CATEGORIES, TOMBSTONE_NAME, folder_prefix, normalize_prefix
from gwarchive.options import (
    AgentProfile,
    AgentSelector,
    ApprovalsForget,
    ApprovalsPrune,
    ApproveAccess,
    AsJsonReport,
    AsJsonTable,
    BasePath,
    DryRun,
    ShowPlan,
    WithShare,
    WithShareRw,
    app,
)
from gwarchive.output import (
    caption,
    console,
    die,
    emit_json,
    new_table,
    note,
    ok,
    plural,
    program,
)
from gwarchive.paths import parts_below, require_archive, resolve_prefix
from gwarchive.tombstone import is_offloaded, read_tombstone_state

# What a folder config in each state means for a launch. `foreign` is absent
# on purpose: a file that is not ours must not even be mentioned, or every
# folder containing an unrelated .access.toml grows a warning nobody can act
# on.
_ACCESS_REFUSALS = {
    "unsafe": f"{ACCESS_NAME} is a symlink or is writable by group or other",
    "corrupt": f"{ACCESS_NAME} is not readable as TOML",
    "forbidden": (
        f"{ACCESS_NAME} tries to set what runs. A folder may choose a profile and name "
        f"folders to share; only {USER_CONFIG_NAME} may define a command."
    ),
}


def _folder_for(selector: str | None, base_path: Path) -> tuple[Path, str]:
    """The archive folder to work in, and its category.

    A prefix or a path, as the option's help says. `resolve_prefix` handles
    prefixes only, so a path is resolved here rather than leaving the help
    promising something that exits 2.
    """
    if selector:
        candidate = Path(selector).expanduser()
        if not normalize_prefix(selector) and candidate.is_dir():
            parts = parts_below(candidate.resolve(), base_path)
            if not parts:
                raise die(f"{selector} is not inside the archive", code=2)
            return _folder_from_parts(parts, base_path)
        # quiet: resolve_prefix prints its own miss, and a second message here
        # made every typo report the same failure twice in different words.
        found = resolve_prefix(selector, base_path, quiet=True)
        if not found:
            raise die(f"no folder matches {selector!r}", code=2)
        parts = parts_below(found, base_path)
        if not parts:  # pragma: no cover -- resolve_prefix only returns archive paths
            raise die(f"{selector!r} is not inside the archive", code=2)
        return found, parts[0]

    parts = parts_below(Path.cwd(), base_path)
    if not parts or len(parts) < 2:
        raise die(
            "not inside an archive folder",
            code=2,
            fix=f"name one: {program()} agent P0104",
        )
    return _folder_from_parts(parts, base_path)


def _names_a_folder(parts: tuple[str, ...] | None) -> bool:
    """True when these components name a NUMBERED folder in a category.

    One rule, both callers. They disagreed, and only one of them was right:
    `_shared_paths` tested `parts_below(...) is None`, and `parts_below(root,
    root)` is `()` -- empty, falsy, and not None. So `--with <the archive
    root>` granted the whole archive and `--with <a category>` granted every
    folder in it, which is the `--with /` this vocabulary exists to prevent.
    """
    return (
        parts is not None
        and len(parts) >= 2
        and parts[0] in CATEGORIES.values()
        and folder_prefix(parts[1]) is not None
    )


def _on_disk_name(directory: Path, name: str) -> str:
    """The spelling the filesystem actually holds for `name` in `directory`.

    macOS returns the case it was ASKED for from `resolve()`, so a selector
    typed `P0001 ALPHA` built a Path the OS accepted and every string-keyed
    lookup disagreed with: approvals are keyed by absolute path, so a
    `revoked` folder read as `absent` -- a blank slate -- and launched, and
    `{name}` carried the typo. Matched by inode, like `parts_below`, and left
    alone when the directory cannot be listed.
    """
    target = directory / name
    try:
        stat = target.stat()
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if os.path.samestat(entry.stat(follow_symlinks=False), stat):
                        return entry.name
                except OSError:
                    continue
    except OSError:
        return name
    return name


def _folder_from_parts(parts: tuple[str, ...], base_path: Path) -> tuple[Path, str]:
    """The archive folder those path components sit in, refusing anything else.

    Any two components under the root used to pass, so `Project/scratch/y` and
    `.gwarchive-cache/x/y` both resolved to a "folder" with `{id}` set to a
    directory name. A folder here is a NUMBERED folder; nothing else is one.
    The name is taken from the directory entry rather than from what was
    typed; see `_on_disk_name`.
    """
    if not _names_a_folder(parts):
        raise die(
            "not inside an archive folder",
            code=2,
            fix=f"name one: {program()} agent P0104",
        )
    category = base_path / parts[0]
    return category / _on_disk_name(category, parts[1]), parts[0]


def _inside_a_folder(path: Path, base_path: Path) -> bool:
    """True when a lexical ANCESTOR of `path` is a folder or is inside one.

    `parts_below` matches by inode and stat follows symlinks, so a folder
    holding `vendor -> <archive root>` made the share text
    `<folder>/vendor/Project/P0002 Beta` walk up to the root and look like a
    plain folder two components below it. Judged by inode, a real folder has
    no ancestor below the root except its category; one that does walked
    through a symlink, whatever its components are spelled. Counting the
    components rather than testing `_names_a_folder` also catches a category
    typed in the wrong case, which the string comparison let through.
    """
    for ancestor in path.parents:
        parts = parts_below(ancestor, base_path)
        if parts is None:
            return False
        if len(parts) >= 2:
            return True
    return False


def _shared_paths(selectors: list[str] | None, base_path: Path) -> list[str]:
    """Resolve each shared folder, refusing rather than silently dropping one.

    A share that quietly disappears gives the agent less than was asked for and
    says nothing, which is the failure you only notice as confusing behaviour
    an hour later. The message names the selector rather than where it came
    from: by this point a folder's shares and the command line's have been
    merged, and inventing a provenance would be guessing.
    """
    out = []
    for selector in selectors or []:
        candidate = Path(selector).expanduser()
        if not normalize_prefix(selector) and candidate.is_dir():
            # A path, as the folder selector already accepts -- but it has to
            # be ABSOLUTE and it has to name a FOLDER. Decided rather than
            # left open: the value of this vocabulary is that a grant is a
            # folder someone can name and audit, and `--with /` would end that
            # quietly. The error says which rule was broken, instead of the
            # misleading "no folder matches" a path used to get.
            #
            # Relative is refused before anything else, because a relative
            # path in a folder's own .access.toml is not auditable: `share =
            # ["."]` reads the same every time, approves once to a stable
            # digest, and then grants a different directory on every launch --
            # the whole archive from the root, the neighbouring project from
            # inside it. A prefix is the cwd-independent way to say this.
            if not candidate.is_absolute():
                raise die(
                    f"cannot share {selector!r}: a relative path names a different folder "
                    "depending on where the command was run",
                    code=2,
                    fix="name it by prefix, or give the path in full",
                )
            # abspath, never resolve: a symlink inside a folder resolves to
            # whatever it points at NOW, so `data -> ../P0002 Beta` approves
            # as a share of P0002 and then, repointed at P0003 with the text
            # unchanged, still approves `ok` while granting P0003. Judged by
            # its spelling, the share names something inside P0001 and is
            # refused -- which is also what makes two components the whole
            # rule: anything deeper is a folder's CONTENTS, not a folder.
            lexical = Path(os.path.abspath(candidate))
            parts = parts_below(lexical, base_path)
            if parts is None:
                raise die(
                    f"cannot share {selector}: it is outside the archive",
                    code=2,
                    fix="shares name folders in the archive; copy what the agent needs into one",
                )
            if len(parts) != 2 or not _names_a_folder(parts) or _inside_a_folder(lexical, base_path):
                raise die(
                    f"cannot share {selector}: that is the archive itself, a category, or something "
                    "inside a folder, not a folder in it",
                    code=2,
                    fix="shares name one numbered folder, so the grant is something you can audit",
                )
            found: Path | None = _folder_from_parts(parts, base_path)[0]
        else:
            # quiet: resolve_prefix prints its own miss, and a second message
            # made one typo report the same failure twice in different words
            # -- the duplication already fixed for the folder selector.
            found = resolve_prefix(selector, base_path, quiet=True)
        if not found:
            raise die(f"cannot share {selector!r}: no folder matches", code=2)
        if is_offloaded(found):
            # Showing an agent an emptied tombstone directory is worse than
            # refusing: it looks like a folder whose contents you deleted.
            raise die(
                f"cannot share {found.name}: it is offloaded",
                code=2,
                fix=f"{program()} restore {shlex.quote(folder_prefix(found.name) or found.name)}",
            )
        out.append(str(found.absolute()))
    return out


@app.command(
    # Everything after `--` belongs to the agent, not to us.
    #
    # `allow_extra_args` ALONE, deliberately. Adding `ignore_unknown_options`
    # also makes every unknown option an agent argument, so `g agent P1
    # --dryrun` silently LAUNCHED with `--dryrun` passed through instead of
    # refusing a mistyped safety flag -- and the same for `--approv`. A typo
    # of the flags that stop a launch must never be the thing that causes one.
    context_settings={"allow_extra_args": True},
)
def agent(
    ctx: typer.Context,
    selector: AgentSelector = None,
    *,
    profile: AgentProfile = None,
    share: WithShare = None,
    share_rw: WithShareRw = None,
    show: ShowPlan = False,
    approve: ApproveAccess = False,
    dry_run: DryRun = False,
    as_json: AsJsonReport = False,
    base_path: BasePath,
) -> None:
    """Start a configured agent in a folder.

    Profiles live in `agents.toml`; a folder may select one, and name folders
    to share, in its own `.access.toml`. A folder cannot say what runs, and
    cannot add arguments unless its profile sets `allow_folder_args`.

        gwarchive agent P0104
        gwarchive agent P0104 --with P0097
        gwarchive agent P0104 -- --model opus
        gwarchive agent --show

    `--json` resolves and prints without launching: an agent would write over
    the JSON the moment it started.
    """
    require_archive(base_path)
    folder, category = _folder_for(selector, base_path)

    tomb_state, _ = read_tombstone_state(folder)
    if tomb_state in ("corrupt", "not-object"):
        # `is_offloaded` reads a corrupt tombstone as NOT offloaded, so the
        # agent would launch into a folder that push, offload, pull and
        # restore all refuse. Better to say so than to hand it a folder whose
        # state nothing else agrees about.
        raise die(f"{TOMBSTONE_NAME} in {folder.name} is unreadable", code=2)
    if is_offloaded(folder):
        raise die(
            f"{folder.name} is offloaded; its files are on the remote",
            code=2,
            fix=f"{program()} restore {shlex.quote(folder_prefix(folder.name) or folder.name)}",
        )

    # One read of the folder config, carried from here on. Re-reading it per
    # check is what let the file be one thing when approved and another when
    # launched.
    try:
        state, access, text = agentconf.read_access(folder)
    except ConfigError as exc:
        raise die(f"{ACCESS_NAME} in {folder.name}: {exc}", code=2) from exc
    if state in _ACCESS_REFUSALS:
        raise die(_ACCESS_REFUSALS[state], code=2)

    # Only a config that is OURS needs approving. `approval_state` keys on the
    # file existing, so without this an unrelated `.access.toml` -- a foreign
    # one, which we ignore entirely -- would still demand approval for
    # something that has no effect on the launch.
    # Always asked, not only when the config parses. A config that was
    # approved and has since been deleted, mangled or replaced by something
    # unrecognisable is a CHANGE -- gating on `state == "ok"` meant deleting
    # the file was the one edit that needed no approval.
    approval = agentconf.approval_state(folder, text)
    if state == "foreign" and approval == "unapproved":
        # Never ours and never approved: there is nothing to approve.
        approval = "absent"

    # Quoted here because both hints below are commands the user pastes, and
    # the selector is whatever they typed. The leading space rides along so the
    # hint needs no `.replace` over the quoted value, which would eat a double
    # space inside it.
    who = f" {shlex.quote(selector)}" if selector else ""

    if approve:
        # Deliberately AFTER the refusals above: approving used to run first,
        # so it would happily record a symlinked, corrupt, foreign or
        # command-bearing file -- copying whatever the symlink pointed at into
        # the approvals store.
        if state != "ok" or text is None:
            raise die(f"nothing to approve: {ACCESS_NAME} is {state}", code=2)
        if dry_run or as_json:
            # --approve is a write. --dry-run must not perform it, and --json
            # owns stdout -- so this prints NOTHING there and exits non-zero,
            # rather than emitting prose into a JSON stream and claiming
            # success for a write it did not do.
            raise die(
                "--approve cannot be combined with --dry-run or --json",
                code=2,
                fix=f"{program()} agent{who} --show   # then --approve",
            )
        # `output.QUIET`, not a from-import: the root callback writes that
        # module global at runtime, so a name bound at import time is the
        # value it had before any flag was parsed -- always False.
        if output.QUIET:
            # Approving is a human reading the thing once, so there is no
            # quiet version of it. --quiet used to silence the contents and
            # record the approval anyway, which is the one outcome the whole
            # mechanism exists to prevent.
            raise die("--approve cannot be combined with --quiet", code=2)
        _print_config(text)
        # The human answers here, after reading it and BEFORE it is recorded:
        # an agent can rewrite the file between --show and --approve, so
        # printing on the way to recording approved contents nobody saw.
        typer.confirm(f"Approve {ACCESS_NAME} in {folder.name}?", err=True, abort=True)
        agentconf.approve(folder, text)
        ok(f"Approved {ACCESS_NAME} in {folder.name}")
        return

    if approval in ("unapproved", "stale", "revoked") and not show:
        if approval == "stale" and not as_json:
            # What changed, not merely that something did. A one-line flip from
            # one profile to another is easy to miss on re-approval. Suppressed
            # under --json, which owns stdout.
            for line in agentconf.approval_diff(folder, text):
                note(Text(f"  {line.rstrip()}"))
        reason = {
            "unapproved": f"{ACCESS_NAME} in {folder.name} has not been approved",
            "stale": f"{ACCESS_NAME} in {folder.name} changed since it was approved",
            "revoked": f"the approved {ACCESS_NAME} in {folder.name} is gone or unreadable",
        }[approval]
        raise die(
            reason,
            code=2,
            fix=f"{program()} agent{who} --show   # then --approve",
        )

    user_state, user_data = agentconf.read_user_config()
    if user_state == "corrupt":
        raise die(f"{agentconf.user_config_path()} is not readable as TOML", code=2)
    if user_state == "absent":
        # Refusing, not falling back to $SHELL. Decided rather than left open:
        # a shell that appears where an agent was asked for reads as a broken
        # launch, and the whole command is about being explicit regarding what
        # runs. But a first run should say what to write, not only that
        # something is missing.
        raise die(
            f"no {agentconf.USER_CONFIG_NAME}: there are no profiles to launch",
            code=2,
            fix=f"write {agentconf.user_config_path()} -- see README.md, 'Agents'",
        )
    user_data = user_data or {}

    try:
        # Merge first, resolve second. `resolve` concatenates the selectors a
        # folder named with the ones given on the command line and leaves them
        # as written, because it knows nothing of the archive root. Resolving
        # only the command-line half -- which this did at first -- hands the
        # agent a folder's share as the literal string "P0097".
        # ctx.args is what followed `--`. It goes last, after the folder's
        # own args, so the keyboard has the final word.
        merged = agentconf.resolve(user_data, access, profile, share or [], share_rw or [], list(ctx.args))
        resolution = agentconf.Resolution(
            profile_name=merged.profile_name,
            shares=tuple(_shared_paths(list(merged.shares), base_path)),
            shares_rw=tuple(_shared_paths(list(merged.shares_rw), base_path)),
            args=merged.args,
            ports=merged.ports,
        )
        chosen = agentconf.select_profile(user_data, resolution.profile_name)
        if access is not None and access.args and not chosen.allow_folder_args:
            # `args` appends to argv, so a folder supplying it can reach a
            # permission flag, or -- for a profile whose `command` stops short
            # of naming what to run, like the container example -- choose the
            # program outright. Refused rather than dropped, so the folder's
            # author is not left believing it took effect.
            raise die(
                f"{ACCESS_NAME} sets 'args', which profile {chosen.name!r} does not allow",
                code=2,
                fix=f"set allow_folder_args = true under [profile.{chosen.name}] if that is intended",
            )
        if resolution.ports:
            # A port is a reachable service, and on darwin the sandbox shares
            # loopback with this machine -- so an unbounded port would let a
            # folder name the one an UNSANDBOXED agent is listening on and be
            # handed it. The profile names the block; the folder picks inside
            # it. Refused rather than clamped, for the same reason as `args`:
            # a grant quietly narrowed is a grant whose author is wrong about
            # what is running.
            if chosen.folder_ports is None:
                raise die(
                    f"ports were asked for, which profile {chosen.name!r} does not allow",
                    code=2,
                    fix=(
                        f"set allow_folder_ports = [low, high] under "
                        f"[profile.{chosen.name}] if that is intended"
                    ),
                )
            low, high = chosen.folder_ports
            outside = sorted({port for port in resolution.ports if not low <= port <= high})
            if outside:
                listed = ", ".join(str(port) for port in outside)
                raise die(
                    f"port {listed} is outside {low}-{high}, which is what profile {chosen.name!r} allows",
                    code=2,
                    fix=f"use a port inside {low}-{high}, or widen allow_folder_ports",
                )
        facts = {
            "folder": str(folder.absolute()),
            "name": folder.name,
            "id": folder_prefix(folder.name) or folder.name,
            "category": category,
            "base": str(base_path.absolute()),
        }
        argv = agentconf.build_argv(
            chosen, facts, resolution.shares, resolution.shares_rw, resolution.args, resolution.ports
        )
        env = agentconf.substitute(list(chosen.env.values()), facts)
    except ConfigError as exc:
        raise die(str(exc), code=2) from exc

    environment = dict(zip(chosen.env, env, strict=True))
    # After the port and share refusals above, so the slots it reports are the
    # ones that survived them: a view built earlier would describe a launch
    # that is not going to happen.
    grant_view = _grant_view(chosen, resolution)
    # A command that names a directory is a path, and here it has to be an
    # absolute one: `./tool` means "wherever I am standing", and once
    # run_agent has chdir'd into the folder that is a place the agent writes.
    if os.path.dirname(argv[0]) and not os.path.isabs(argv[0]):
        raise die(
            f"command {argv[0]!r} is a relative path, which would be looked for inside the folder",
            code=2,
            fix=f"give an absolute path, or a bare name found on PATH, in {agentconf.user_config_path()}",
        )
    # Search ONLY absolute PATH entries that are outside the archive. A bare
    # name would otherwise be looked up again by exec after run_agent chdirs
    # into the folder, where a planted binary wins; `which()` returns the
    # entry that matched, so a relative one -- `bin`, `.`, an empty element --
    # would be handed back pointing inside that folder for us to resolve; and
    # an ABSOLUTE one can be inside it too, because `uv run`, a venv or direnv
    # put `<folder>/.venv/bin` at the front, in a directory the agent writes.
    raw_path = os.environ.get("PATH")
    search = [
        entry
        for entry in (raw_path or "").split(os.pathsep)
        if os.path.isabs(entry)
        # Both spellings, because a symlinked `<folder>/.venv` resolves
        # outside and the realpath alone would keep the entry that stands
        # inside. realpath rather than resolve(): a symlink loop raises
        # RuntimeError from the latter on 3.11 and 3.12.
        and all(
            parts_below(Path(spelling), base_path) is None
            for spelling in (os.path.abspath(entry), os.path.realpath(entry))
        )
    ]
    resolved = None
    if search or os.path.isabs(argv[0]):
        # An absolute argv[0] is checked directly and never consults `path`,
        # so it still resolves when there is no absolute entry to search. An
        # empty search would be split back into one relative entry instead.
        resolved = shutil.which(argv[0], path=os.pathsep.join(search))
    if resolved is not None:
        # The binary itself can be a symlink into the archive, and an absolute
        # argv[0] is never filtered -- only the path entries are.
        resolved = os.path.realpath(resolved)
        if parts_below(Path(resolved), base_path) is not None:
            raise die(
                f"{argv[0]} resolves inside the archive",
                code=2,
                fix=f"install it outside the archive, or fix 'command' in {agentconf.user_config_path()}",
            )
    if resolved is None:
        raise die(
            f"{argv[0]} is not on your PATH",
            code=2,
            fix=f"install it, or fix 'command' in {agentconf.user_config_path()}",
        )
    argv = [resolved, *argv[1:]]

    if as_json:
        emit_json(
            {
                "folder": facts["folder"],
                "profile": chosen.name,
                "argv": argv,
                "env": environment,
                "shares": list(resolution.shares),
                "shares_rw": list(resolution.shares_rw),
                "ports": list(resolution.ports),
                "access": state,
                "approval": approval,
                "replace_process": chosen.replace_process,
                "grant": _grant_json(grant_view),
            }
        )
        return

    launching = not (show or dry_run)
    _report(folder, chosen.name, argv, environment, state, approval, launching, show, text, grant_view)
    if not launching:
        return

    # The last thing this process does. Every refusal above had to come first,
    # because by default this replaces the process and nothing below it runs:
    # with `exec`, the typer.Exit is unreachable, and it is only reached by a
    # profile that set `exec = false`, which wants its exit code honoured.
    launch_env = dict(environment)
    # The child starts in the folder, so an unfiltered PATH lets its own
    # `#!/usr/bin/env sh` wrappers resolve `sh` from a `bin`, `.` or in-archive
    # entry -- the planted binary this command just refused to launch. A
    # profile that sets PATH itself is trusted: it is an executable key and
    # names what runs. Kept out of `environment`, which --json prints as the
    # profile's own env.
    # An empty filtered PATH -- or none at all when PATH was unset -- would
    # search the cwd -- the folder -- after run_agent chdirs, which is exactly
    # what this filter exists to stop.
    launch_env.setdefault("PATH", os.pathsep.join(search) or os.defpath)
    raise typer.Exit(external.run_agent(argv, launch_env, folder, chosen.replace_process))


# ---------------------------------------------------------------------------
# Grants
#
# A profile name is the thing a folder chooses, and on its own it says
# nothing: `profile = "omp-ops-nix"` is a label, and finding out what it hands
# over means reading agents.toml, then whatever built the sandbox, then that
# tool's source. The point of what follows is that `--show` answers the
# question instead.
#
# Everything here is DISPLAY. Nothing read from a grants file reaches argv,
# the environment or the launch -- a profile whose description is missing or
# malformed still runs, because the sandbox governs the launch and this file
# only talks about it. Which is also why the state is shown rather than
# swallowed: a profile that claims a description and cannot produce one is
# worth a line, and silence here would be the one failure that matters.
# ---------------------------------------------------------------------------

_GRANT_LABEL = 10
"""Column width for the labels, so continuation lines line up under them."""

_GRANT_WRAP = 88
"""Where the package list folds. Fixed rather than taken from the terminal,
so the output a test asserts against is the output you see."""

_THIS_LAUNCH = "   \u2190 this launch"
"""Marks the lines a slot filled, which is what separates the standing grant
from what this particular command spends on it."""


@dataclass(frozen=True)
class _GrantView:
    """A profile's declared grant, and the slots this launch fills in it.

    One parameter rather than six on `_report`: the standing half and the
    per-launch half are only interesting together, and passing them apart
    invites a caller that renders one without the other.
    """

    state: str
    path: Path | None = None
    grant: agentconf.Grant | None = None
    reason: str | None = None
    shares: tuple[str, ...] = ()
    shares_rw: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()


def _grant_view(profile: agentconf.Profile, resolution: agentconf.Resolution) -> _GrantView:
    """Read what the profile points at, pairing it with this launch's slots.

    ``unset`` is its own state and not an error: a profile may simply not
    describe itself -- `omp-bare` runs an unsandboxed agent, where "what can
    it reach" has the short answer -- and that must read differently from one
    that promises a description and has lost it.
    """
    if profile.grants_file is None:
        return _GrantView(state="unset")
    state, grant, reason = agentconf.read_grants(profile.grants_file)
    return _GrantView(
        state=state,
        path=profile.grants_file,
        grant=grant,
        reason=reason,
        shares=resolution.shares,
        shares_rw=resolution.shares_rw,
        ports=resolution.ports,
    )


def _store_phrase(grant: agentconf.Grant) -> str:
    """What the store exposure means, rather than the word that encodes it.

    ``whole`` is the one that needs saying out loud. It is what `allowNix`
    does -- the sandbox swaps a path-by-path allowlist for all of /nix/store
    -- and its consequence is that the package list below it stops being a
    boundary. Rendering that as the bare word `whole` would put the single
    most important fact about the grant in the one place nobody looks.
    """
    if grant.store == "closure":
        return f"the closure of the {plural(len(grant.packages), 'package')} below, and nothing else"
    if grant.store == "whole":
        return "the WHOLE of /nix/store -- the package list below stops bounding what can run"
    return grant.store or "not stated"


def _grant_rows(view: _GrantView) -> list[tuple[str, list[str]]]:
    """``(label, lines)`` pairs for the full rendering, skipping empty sections.

    Paths appear exactly as the builder wrote them, ``$HOME/.omp`` and
    ``$GWA_SSH_AUTH_DIR`` included. Expanding them here would invent a
    resolution nothing actually performs -- the sandbox expands those itself,
    at launch, from its own environment -- and the unexpanded form is the one
    you can go and check against what built it.
    """
    grant = view.grant
    if grant is None:  # pragma: no cover -- callers check the state first
        return []
    rows: list[tuple[str, list[str]]] = [("store", [_store_phrase(grant)])]
    if grant.network:
        rows.append(("network", [grant.network]))
    if grant.packages:
        # break_on_hyphens=False, or `pi-meridian-extension` folds into
        # `pi-` and `meridian-extension` and reads as two packages.
        rows.append(
            (
                "packages",
                textwrap.wrap(", ".join(grant.packages), width=_GRANT_WRAP, break_on_hyphens=False),
            )
        )
    for label, standing, filled in (
        ("read", grant.read, view.shares),
        ("write", grant.write, view.shares_rw),
    ):
        lines = [*standing, *(f"{path}{_THIS_LAUNCH}" for path in filled)]
        if lines:
            rows.append((label, lines))
    if grant.masked:
        rows.append(("masked", list(grant.masked)))
    ports = [", ".join(str(port) for port in grant.ports)] if grant.ports else []
    if view.ports:
        ports.append(", ".join(str(port) for port in view.ports) + _THIS_LAUNCH)
    if ports:
        rows.append(("ports", ports))
    slots = [
        f"{name} {used}/{total}"
        for name, used, total in (
            ("read", len(view.shares), grant.share_slots),
            ("write", len(view.shares_rw), grant.share_rw_slots),
            ("ports", len(view.ports), grant.port_slots),
        )
        if total
    ]
    if slots:
        # The ceiling, not just what was spent. "2 of 3" is a fact about the
        # grant that neither half knows alone, and it is the number that says
        # whether one more `--with` will be refused.
        rows.append(("slots", ["  ".join(slots)]))
    if grant.notes:
        rows.append(("notes", list(grant.notes)))
    return rows


def _grant_summary(view: _GrantView) -> str | None:
    """The one line a plain launch gets, or None when there is nothing to say.

    A launch report should stay short -- `--show` is where the whole thing
    lives -- but "the whole of /nix/store" is not a detail, and a profile
    pointing at a description it cannot read is worth hearing about at the
    moment it is used rather than the next time somebody inspects it.
    """
    if view.state == "unset":
        return None
    if view.state != "ok" or view.grant is None:
        detail = view.reason or "no such file"
        return f"grant: unavailable -- {view.path} is {detail}"
    grant = view.grant
    return f"grant: {grant.sandbox or 'unnamed'}  \u00b7  {_store_phrase(grant)}"


def _grant_json(view: _GrantView) -> dict[str, object]:
    """The same grant, machine-readable, with one shape in every state.

    `read`, `write` and `ports` here are the STANDING grant only. What this
    launch spends on the slots is already the payload's own `shares`,
    `shares_rw` and `ports`, and emitting it twice would leave a consumer to
    guess which copy to believe. `slots` is where the two meet, because
    used-against-total is the fact neither list carries.

    Every key is present whatever the state, so a caller reading across
    profiles -- some sandboxed, some not, some with a description that has
    gone missing -- gets rows it can line up rather than three shapes.
    """
    grant = view.grant or agentconf.Grant()
    return {
        "state": view.state,
        "path": str(view.path) if view.path is not None else None,
        "reason": view.reason,
        "sandbox": grant.sandbox,
        "store": grant.store,
        "network": grant.network,
        "packages": list(grant.packages),
        "read": list(grant.read),
        "write": list(grant.write),
        "masked": list(grant.masked),
        "ports": list(grant.ports),
        "slots": {
            "read": {"used": len(view.shares), "total": grant.share_slots},
            "write": {"used": len(view.shares_rw), "total": grant.share_rw_slots},
            "ports": {"used": len(view.ports), "total": grant.port_slots},
        },
        "notes": list(grant.notes),
    }


def _print_grant(view: _GrantView) -> None:
    """The full rendering, under `--show` only.

    `note`, not `detail`, for the same reason the argv is: detail is
    --verbose-only, and this is the thing the flag exists to display.
    """
    if view.state != "ok" or view.grant is None:
        return
    caption(f"grant ({view.grant.sandbox or 'unnamed'}):")
    for label, lines in _grant_rows(view):
        for index, line in enumerate(lines):
            shown = label if index == 0 else ""
            note(Text(f"  {shown:<{_GRANT_LABEL}}{line}"))


def _print_config(text: str) -> None:
    """The config's CONTENTS, not just its state.

    Approving is meant to be a human reading the thing once, and
    `.access.toml` is a dotfile that is easy to skim past in a folder pulled
    from another machine. Shown before recording an approval, so "approved" is
    never something you agreed to sight unseen.
    """
    caption(f"{ACCESS_NAME}:")
    for line in text.splitlines():
        note(Text(f"  | {line}"))


def _report(
    folder: Path,
    profile_name: str,
    argv: list[str],
    env: dict[str, str],
    access_state: str,
    approval: str,
    launching: bool,
    show: bool,
    text: str | None,
    grant: _GrantView,
) -> None:
    """The human-readable plan. Same shape whether or not a launch follows.

    Everything here goes through `Text`, never an f-string into a markup
    argument: a folder called `P0001 Alpha [draft]` is ordinary in this
    archive, and Rich would read the brackets as a style tag and delete them.

    `note`, not `detail`: detail is --verbose-only, so the argv -- the single
    thing --show exists to display -- was invisible without it.
    """
    note(Text(f"{folder.name}  ·  profile {profile_name}"))
    note(Text(f"  {shlex.join(argv)}"))
    for key, value in env.items():
        note(Text(f"  {key}={value}"))
    if access_state == "ok":
        note(Text(f"  {ACCESS_NAME}: {approval}"))
    summary = _grant_summary(grant)
    if summary is not None and not show:
        # Under --show the full block follows and opens with the same
        # sentence; printing both put the one line that matters twice, two
        # lines apart, which reads as a rendering bug rather than emphasis.
        note(Text(f"  {summary}"))
    if show:
        _print_grant(grant)
        if text is not None:
            _print_config(text)
    if not launching:
        note("not launching")


# ---------------------------------------------------------------------------
# `approvals` -- the store that `agent` reads, from the outside.
#
# Its own command rather than a flag on `agent`, for the reason agentconf
# states about `prune` and `forget`: neither may run on the launch path,
# because both clear the record that was about to refuse. Keeping them here
# but in a separate command keeps that true by construction -- nothing in the
# launch path can reach them -- while `agent` stays a command that resolves
# and execs, with every refusal before the exec.
# ---------------------------------------------------------------------------

_APPROVAL_STYLES = {
    "live": "green",
    "offloaded": "dim yellow",
    "revoked": "yellow",
    "unknown": "yellow",
    "gone": "dim",
}


@app.command("approvals")
def approvals(
    *,
    forget: ApprovalsForget = None,
    prune: ApprovalsPrune = False,
    dry_run: DryRun = False,
    as_json: AsJsonTable = False,
    base_path: BasePath,
) -> None:
    """List recorded agent approvals, or drop them.

    With no options this only reads. `--forget` drops one record, named by the
    path the listing shows, and `--prune` drops every record under the archive
    whose folder is gone -- which is the only status that is prunable.
    """
    if forget is not None and prune:
        raise die("--forget names one record and --prune finds them; use one.", code=2)
    if forget is not None:
        _approvals_forget(forget, dry_run=dry_run, as_json=as_json)
    elif prune:
        _approvals_prune(base_path, dry_run=dry_run, as_json=as_json)
    else:
        _approvals_list(as_json=as_json)


def _approvals_list(*, as_json: bool) -> None:
    """Every record and what has become of its folder.

    Read-only, so it does not `require_archive`: the store lives outside the
    archive, and a record whose archive is unreachable is exactly the thing
    somebody would run this to look at.
    """
    records = agentconf.list_approvals()
    if as_json:
        emit_json(
            [
                {
                    "folder": str(item.folder),
                    "status": item.status,
                    "approved_at": item.approved_at,
                    "prunable": item.status == "gone",
                }
                for item in records
            ]
        )
        return
    if not records:
        note(f"No approvals recorded. One is written by:  {program()} agent --approve")
        return

    table = new_table("Agent Approvals")
    table.add_column("Status", style="yellow", no_wrap=True)
    table.add_column("Approved", style="cyan", no_wrap=True)
    # The stored key in full, not a path shortened against the archive: this
    # column is what `--forget` takes, and a relative path would resolve
    # against the cwd instead and quietly match nothing. Last and in its own
    # column, because a folder name may contain anything -- including the
    # brackets that would otherwise read as markup.
    table.add_column("Folder", style="green")
    for item in records:
        table.add_row(
            Text(item.status, style=_APPROVAL_STYLES.get(item.status, "")),
            Text(item.approved_at or "-"),
            Text(str(item.folder)),
        )
    console.print(table)

    stale = [item for item in records if item.status == "gone"]
    if stale:
        caption(f"{plural(len(stale), 'record')} with no folder.  {program()} approvals --prune")


def _approvals_forget(selector: str, *, dry_run: bool, as_json: bool) -> None:
    """Drop one record, named by path.

    Deliberately unconditional, as `agentconf.forget` is: it does not ask
    whether the folder exists, is offloaded, or still has a config. A person
    asked. This is the way out of `revoked` -- "yes, I deleted that config on
    purpose" -- and nothing else offers one.
    """
    folder = Path(selector).expanduser()
    found = agentconf.forget(folder, dry_run=dry_run)
    if not as_json:
        if not found:
            note(f"No approval recorded for {folder}")
        elif dry_run:
            note(f"Would forget the approval for {folder}")
        else:
            ok(f"Forgot the approval for {folder}")
    if as_json:
        emit_json({"folder": str(folder), "forgotten": found and not dry_run, "dry_run": dry_run})


def _approvals_prune(base_path: Path, *, dry_run: bool, as_json: bool) -> None:
    """Drop every record under the archive whose folder is gone.

    The empty-root check is here as well as in `agentconf.prune` because that
    one returns an empty list for "nothing to prune" and for "this archive
    looks unmounted" alike, and those must not read the same. An unmounted
    volume record-by-record is indistinguishable from an archive whose every
    folder was deleted, so it exits 2 rather than reporting a clean sweep.
    """
    require_archive(base_path)
    try:
        mounted = base_path.resolve(strict=True).is_dir() and any(base_path.iterdir())
    except OSError:
        mounted = False
    if not mounted:
        raise die(
            f"{base_path} is empty, so it cannot be told from an archive whose volume is not mounted.",
            code=2,
            fix=f"mount it, or use:  {program()} approvals --forget PATH",
        )

    dropped = agentconf.prune(base_path, dry_run=dry_run)
    if as_json:
        emit_json(
            [
                {"folder": str(item.folder), "approved_at": item.approved_at, "dry_run": dry_run}
                for item in dropped
            ]
        )
        return
    if not dropped:
        note("Nothing to prune: every recorded folder is still there.")
        return
    for item in dropped:
        caption(f"  {item.folder}")
    verb = "Would drop" if dry_run else "Dropped"
    ok(f"{verb} {plural(len(dropped), 'approval')} whose folder is gone.")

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

import shlex
import shutil
from pathlib import Path

import typer
from rich.text import Text

from gwarchive import agentconf, external
from gwarchive.agentconf import ACCESS_NAME, USER_CONFIG_NAME, ConfigError
from gwarchive.naming import folder_prefix
from gwarchive.options import (
    AgentProfile,
    AgentSelector,
    ApproveAccess,
    AsJsonReport,
    BasePath,
    DryRun,
    ShowPlan,
    WithShare,
    WithShareRw,
    app,
)
from gwarchive.output import (
    caption,
    die,
    emit_json,
    note,
    ok,
    program,
)
from gwarchive.paths import parts_below, require_archive, resolve_prefix
from gwarchive.tombstone import is_offloaded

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
    """The archive folder to work in, and its category."""
    if selector:
        found = resolve_prefix(selector, base_path)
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
    return base_path / parts[0] / parts[1], parts[0]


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
        found = resolve_prefix(selector, base_path)
        if not found:
            raise die(f"cannot share {selector!r}: no folder matches", code=2)
        out.append(str(found.absolute()))
    return out


@app.command()
def agent(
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
    to share, in its own `.access.toml`. A folder can never say what runs.

        gwarchive agent P0104
        gwarchive agent P0104 --with P0097
        gwarchive agent --show

    `--json` resolves and prints without launching: an agent would write over
    the JSON the moment it started.
    """
    require_archive(base_path)
    folder, category = _folder_for(selector, base_path)

    if approve:
        try:
            agentconf.approve(folder)
        except ConfigError as exc:
            raise die(str(exc), code=2) from exc
        ok(f"Approved {ACCESS_NAME} in {folder.name}")
        return

    if is_offloaded(folder):
        raise die(
            f"{folder.name} is offloaded; its files are on the remote",
            code=2,
            fix=f"{program()} pull {folder_prefix(folder.name) or folder.name}",
        )

    state, access = agentconf.read_access(folder)
    if state in _ACCESS_REFUSALS:
        raise die(_ACCESS_REFUSALS[state], code=2)

    # Only a config that is OURS needs approving. `approval_state` keys on the
    # file existing, so without this an unrelated `.access.toml` -- a foreign
    # one, which we ignore entirely -- would still demand approval for
    # something that has no effect on the launch.
    approval = agentconf.approval_state(folder) if state == "ok" else "absent"
    if approval in ("unapproved", "stale") and not show:
        raise die(
            f"{ACCESS_NAME} in {folder.name} has not been approved"
            if approval == "unapproved"
            else f"{ACCESS_NAME} in {folder.name} changed since it was approved",
            code=2,
            fix=f"{program()} agent {selector or ''} --show   # then --approve".replace("  ", " "),
        )

    user_state, user_data = agentconf.read_user_config()
    if user_state == "corrupt":
        raise die(f"{agentconf.user_config_path()} is not readable as TOML", code=2)
    user_data = user_data or {}

    try:
        # Merge first, resolve second. `resolve` concatenates the selectors a
        # folder named with the ones given on the command line and leaves them
        # as written, because it knows nothing of the archive root. Resolving
        # only the command-line half -- which this did at first -- hands the
        # agent a folder's share as the literal string "P0097".
        merged = agentconf.resolve(user_data, access, profile, share or [], share_rw or [])
        resolution = agentconf.Resolution(
            profile_name=merged.profile_name,
            shares=tuple(_shared_paths(list(merged.shares), base_path)),
            shares_rw=tuple(_shared_paths(list(merged.shares_rw), base_path)),
            args=merged.args,
        )
        chosen = agentconf.select_profile(user_data, resolution.profile_name)
        facts = {
            "folder": str(folder.absolute()),
            "name": folder.name,
            "id": folder_prefix(folder.name) or folder.name,
            "category": category,
            "base": str(base_path.absolute()),
        }
        argv = agentconf.build_argv(chosen, facts, resolution.shares, resolution.shares_rw, resolution.args)
        env = agentconf.substitute(list(chosen.env.values()), facts)
    except ConfigError as exc:
        raise die(str(exc), code=2) from exc

    environment = dict(zip(chosen.env, env, strict=True))
    if shutil.which(argv[0]) is None:
        raise die(
            f"{argv[0]} is not on your PATH",
            code=2,
            fix=f"install it, or fix 'command' in {agentconf.user_config_path()}",
        )

    if as_json:
        emit_json(
            {
                "folder": facts["folder"],
                "profile": chosen.name,
                "argv": argv,
                "env": environment,
                "shares": list(resolution.shares),
                "shares_rw": list(resolution.shares_rw),
                "access": state,
                "approval": approval,
                "replace_process": chosen.replace_process,
            }
        )
        return

    launching = not (show or dry_run)
    _report(folder, chosen.name, argv, environment, state, approval, launching, show)
    if not launching:
        return

    # The last thing this process does. Every refusal above had to come first,
    # because by default this replaces the process and nothing below it runs:
    # with `exec`, the typer.Exit is unreachable, and it is only reached by a
    # profile that set `exec = false`, which wants its exit code honoured.
    raise typer.Exit(external.run_agent(argv, environment, folder, chosen.replace_process))


def _report(
    folder: Path,
    profile_name: str,
    argv: list[str],
    env: dict[str, str],
    access_state: str,
    approval: str,
    launching: bool,
    show: bool,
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
    if show:
        # The contents, not just the state. Approving is meant to be a human
        # reading the thing once, and `.access.toml` is a dotfile that is easy
        # to skim past in a folder pulled from somewhere else.
        body = agentconf.access_text(folder)
        if body:
            caption(f"{ACCESS_NAME}:")
            for line in body.splitlines():
                note(Text(f"  | {line}"))
    if not launching:
        note("not launching")

"""Agent launcher configuration: `agents.toml` (yours) and `.access.toml` (a folder's).

`g agent` runs a command this file resolves. That single sentence is the whole
threat model: the folder half of this configuration lives inside a directory an
agent can write to, so if a folder could name the command, any agent able to
write its own project could have arbitrary argv executed as you, outside
whatever confined it, on its next launch.

Hence the split this module exists to enforce. Keys divide into two kinds:

    executable   command, env, share_args, share_rw_args, exec,
                 port_args, allow_folder_ports, grants_file
    declarative  profile, share, share_rw
    opt-in       args, ports -- see below

`args` is the awkward one, and it is called out rather than filed under
"declarative": it appends to the agent's argv, so for any command with a
permission flag -- or a profile whose `command` stops short of naming what to
run -- a folder could change what happens. It is therefore refused unless the
chosen profile sets `allow_folder_args = true`.

`ports` is the other. A folder's tests bind an ephemeral loopback port and
connect to it, which no fixed list can predict, so the folder names the ports
it needs -- but a port is a reachable service, and a sandbox sharing loopback
with this machine would hand over whatever answers there. So the profile sets
`allow_folder_ports = [low, high]` and the folder picks inside it; a port
outside is refused, and a profile that says nothing allows none. The bound and
the template that spends it (`port_args`) are executable keys, because a bound
the bounded can set is not one.

The other executable keys are read ONLY from the user config, which lives
outside the archive. A folder may *select* a profile you already trust and name folders it
wants shown -- never what runs. `read_access` refuses a folder file that
oversteps rather than ignoring the offending key, because silently dropping it
would leave the folder's author believing something took effect.

Both readers are tolerant in the same spirit as `tombstone`: this is untrusted
input that arrives over the network. `.access.toml` travels with the folder, so
a file read here may have been written on another machine, restored from a
backup, or pushed by someone else -- which is also why it is deliberately NOT
in the `.gwarchive-*` namespace, whose members are stripped from both the
rclone and the tarball paths (`naming._reserved_member`).

The name `.access.toml` is not reserved, so a folder may carry one that belongs
to something else entirely. A file with none of our declarative keys is
therefore treated as ABSENT rather than as an error -- `g agent` must not break
in a folder that merely shares the name. A file carrying only executable keys is
likewise not ours, so it is ignored; it grants nothing precisely because nothing
reads it.
"""

import contextlib
import difflib
import errno
import hashlib
import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from gwarchive import clock
from gwarchive.tombstone import is_offloaded

ACCESS_NAME = ".access.toml"
"""The per-folder file. Travels with the folder; see the module docstring."""

USER_CONFIG_NAME = "agents.toml"
"""The per-user file, under ``$XDG_CONFIG_HOME/gwarchive`` or ``~/.config/gwarchive``."""

EXECUTABLE_KEYS = frozenset(
    {
        "command",
        "env",
        "share_args",
        "share_rw_args",
        "exec",
        "port_args",
        "allow_folder_ports",
        "grants_file",
    }
)
"""Keys that decide what runs. User config only -- see the module docstring."""

DECLARATIVE_KEYS = frozenset({"profile", "share", "share_rw", "args", "ports"})
"""Keys a folder may carry. They choose among what you already trust, and name data."""

_FACT_TOKENS = frozenset({"folder", "name", "id", "category", "base"})
"""Placeholders every template may use. ``path`` and ``port`` are extra, and
only for share arguments and port arguments respectively."""

# A token is a brace-wrapped identifier. A brace that does not open one -- `{`,
# `a{b` -- is left alone, so a command wanting a literal brace still works.
#
# `${X}` therefore DOES match, and raises. That is deliberate: nothing here
# expands shell variables, so a `${X}` written in a template would otherwise
# reach the agent verbatim and look like a substitution that silently failed.
# Saying so is better than passing it through. The cost is that a literal
# `${X}` cannot be sent to an agent; nothing has wanted to yet.
_TOKEN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(ValueError):
    """Invalid configuration. The command layer turns this into exit 2."""


@dataclass(frozen=True)
class Profile:
    """One launchable profile, as resolved from the user config."""

    name: str
    command: tuple[str, ...]
    share_args: tuple[str, ...] = ()
    share_rw_args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    replace_process: bool = True
    allow_folder_args: bool = False
    port_args: tuple[str, ...] = ()
    #: The inclusive range a folder's ``ports`` must fall inside. ``None``
    #: means a folder may not name ports at all, which is the default: this
    #: is the bound that makes a folder-named port safe, and it lives here,
    #: in the file a launched agent cannot write.
    folder_ports: tuple[int, int] | None = None
    #: Where this profile's `Grant` is written down. Executable, like the
    #: rest: a folder that could name its own description could describe
    #: itself as narrow and be believed. See `read_grants`.
    grants_file: Path | None = None


@dataclass(frozen=True)
class Access:
    """What a folder's `.access.toml` asked for. Declarative keys only, by construction."""

    profile: str | None = None
    share: tuple[str, ...] = ()
    share_rw: tuple[str, ...] = ()
    args: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()


@dataclass(frozen=True)
class Resolution:
    """The three sources settled into one answer. See `resolve`."""

    profile_name: str
    shares: tuple[str, ...] = ()
    shares_rw: tuple[str, ...] = ()
    args: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()


def user_config_path() -> Path:
    """Where the user config lives, honouring ``$XDG_CONFIG_HOME``.

    Read from the environment on every call rather than cached at import: a
    module-level constant would capture whatever the first import saw, and the
    command tests repoint ``$XDG_CONFIG_HOME`` per test so they never read the
    developer's own config.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "gwarchive" / USER_CONFIG_NAME


def _strings(value: object, key: str) -> tuple[str, ...] | None:
    """A list-of-strings field, None if absent, ConfigError if it is anything else.

    Refusing rather than ignoring, because these become argv. A dropped element
    does not fail -- it launches something subtly different from what was
    written, and says nothing. This module's whole posture is that a config
    which cannot be honoured is an error rather than a silence.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{key!r} must be a list of strings")
    return tuple(str(item) for item in value)


def _ports(value: object, key: str) -> tuple[int, ...] | None:
    """A list-of-ports field, None if absent, ConfigError if it is anything else.

    Refusing rather than coercing. ``"8000"`` is not a port here: a folder that
    writes one and gets it accepted learns that quoting does not matter, and
    the next thing it quotes is something where it does. Booleans are rejected
    explicitly because ``isinstance(True, int)`` is true in Python and
    ``[true]`` would otherwise grant port 1.
    """
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(item, int) and not isinstance(item, bool) for item in value
    ):
        raise ConfigError(f"{key!r} must be a list of port numbers")
    for item in value:
        if not 1 <= int(item) <= 65535:
            raise ConfigError(f"{key!r}: {item} is not a port number (1-65535)")
    return tuple(int(item) for item in value)


def _str_map(value: object, key: str) -> Mapping[str, str] | None:
    """A table of string-to-string, None if absent, ConfigError otherwise.

    One wrong value used to discard the WHOLE table, so `env` with a single
    integer in it launched with no environment at all and no message.
    """
    if value is None:
        return None
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(item, str) for k, item in value.items()
    ):
        raise ConfigError(f"{key!r} must be a table of strings")
    return {str(k): str(item) for k, item in value.items()}


def _load(path: Path) -> tuple[str, dict[str, object] | None]:
    """Parse a TOML file into ``(state, data)``: ``absent``, ``corrupt`` or ``ok``.

    ValueError, not just ``tomllib.TOMLDecodeError`` (a subclass): a file that is
    not valid UTF-8 raises UnicodeDecodeError from ``read_text``, also a
    ValueError, and that has to read as corrupt rather than crash every caller.
    """
    if not path.is_file():
        return "absent", None
    try:
        return "ok", tomllib.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return "corrupt", None


def read_user_config(path: Path | None = None) -> tuple[str, dict[str, object] | None]:
    """The user config: ``absent`` / ``corrupt`` / ``ok``.

    No safety checks on this one. It is yours, it lives outside the archive, and
    nothing writes it but you -- the checks in `read_access` exist because that
    file arrives from elsewhere.
    """
    return _load(path if path is not None else user_config_path())


# Both are spelled through getattr because neither flag exists on Windows, and
# `os.O_NOFOLLOW` there is an AttributeError at IMPORT -- of a module the whole
# command tree loads, so every command would die over a flag one of them uses.
# Zero is the identity for `|`, and `_read_access_file` says what it does
# instead when the flag is missing.
_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK: int = getattr(os, "O_NONBLOCK", 0)

_SYMLINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK})
"""What ``O_NOFOLLOW`` raises on a symlink: ELOOP on Linux and macOS, EMLINK on the BSDs."""


def _read_access_file(folder: Path) -> tuple[str, str | None]:
    """The folder config's text, through ONE descriptor: ``absent`` / ``unsafe`` / ``corrupt`` / ``ok``.

    Text comes back only with ``ok``. It is the raw text, not the parsed table:
    a comment is content a human should be shown again if it changes, and
    hashing the parse would call a rewritten comment identical.

    Everything asked about the file is asked of the descriptor, and that is the
    point of this function. It used to be `is_file()`, then `is_symlink()`,
    then `stat()`, then `read_text()` -- four separate looks at a NAME, in a
    directory the launched agent can write. Between any two of them the name
    could be pointed somewhere else, so "it is not a symlink" and "it is not
    group-writable" described a file that was not necessarily the one read. The
    damage was bounded, because the bytes read were still the bytes hashed and
    approved, but the symlink refusal was advisory: swap a regular file for a
    link after the check and the link was followed, and a folder got to speak
    for a file outside itself. An open descriptor cannot be re-pointed, so the
    mode that is checked, the type that is checked and the bytes that are
    returned now all belong to one file.

    Three details, each of which is a state this function must not get wrong:

    ``O_NOFOLLOW`` makes the kernel refuse a symlink in the same call that would
    have followed it. That refusal is ELOOP (EMLINK on the BSDs), which is an
    OSError like any other -- caught generically it would read as ``corrupt``
    and tell the user their TOML is broken. It is ``unsafe``. A DANGLING link
    is ``unsafe`` too, where it used to be ``absent``: telling the two apart
    takes a second look at the name, which is the thing being removed.

    ``O_NONBLOCK`` is for a FIFO. Opening one read-only blocks until a writer
    turns up, so `mkfifo .access.toml` -- one line, from inside the folder --
    would hang every `g agent` there forever. `is_file()` used to turn a FIFO
    away before any open; now the open comes first, so it must not block. On a
    regular file the flag does nothing.

    The descriptor is a plain int until `fstat` has called it a regular file.
    `os.fdopen` on a directory raises, and for a descriptor it was handed it
    does NOT close it on the way out, so wrapping first would leak one per
    launch in a folder holding a directory of this name.

    Only the final path component is protected: `O_NOFOLLOW` says nothing about
    a symlinked parent. That is the right boundary -- the folder is whatever
    the command resolved, and the question here is what that folder says.
    """
    path = folder / ACCESS_NAME
    if not _NOFOLLOW and path.is_symlink():
        # No O_NOFOLLOW (Windows). The advisory check is all there is, and
        # advisory beats following every link without a word.
        return "unsafe", None
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return "absent", None
    except OSError as exc:
        # Anything else means something IS there and cannot be read -- a file
        # with no read bit, most often. That was `corrupt` before, and a
        # refusal is the right answer to "present but unreadable".
        return ("unsafe" if exc.errno in _SYMLINK_ERRNOS else "corrupt"), None
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            # A directory, a FIFO, a device: not a config, same as before.
            return "absent", None
        if mode & 0o022:
            # Group- or other-writable. Checked BEFORE the read, as it always
            # was, so a writable file is unsafe whatever it contains.
            return "unsafe", None
        # Text mode with universal newlines, exactly what `read_text` did:
        # every approval already on disk is a digest of text read that way.
        with os.fdopen(fd, encoding="utf-8", closefd=False) as handle:
            return "ok", handle.read()
    except (ValueError, OSError):
        # ValueError covers UnicodeDecodeError: bytes that are not UTF-8.
        return "corrupt", None
    finally:
        os.close(fd)


def read_access(folder: Path) -> tuple[str, Access | None, str | None]:
    """A folder's `.access.toml`, and which of six states it is in.

    ``absent`` / ``unsafe`` / ``corrupt`` / ``foreign`` / ``forbidden`` / ``ok``.

    The distinction between ``foreign`` and ``forbidden`` is the load-bearing
    one, and it is not symmetric on purpose:

    ``foreign``   none of our declarative keys, so the file is not ours. Treated
                  as absent by callers. The name is unreserved and perfectly
                  ordinary, so another tool's file must not break `g agent`.
    ``forbidden`` ours -- it selects a profile or names shares -- AND it carries
                  an executable key. Refused loudly. This is the attack the
                  module exists to stop, and a folder that tries it has to hear
                  about it rather than have the key quietly dropped.

    A file carrying executable keys and nothing else is ``foreign``: not ours,
    so never read, so it grants nothing.
    """
    # ONE read. The bytes parsed here are the bytes the caller hands to
    # `approval_state`, so the file cannot be one thing when it is checked and
    # another when it is used. Re-reading in each function left exactly that
    # gap, and a process with write access to the folder -- an agent already
    # running in it -- could sit in the middle of it. `_read_access_file`
    # closes the same gap one level down, between the checks and the read.
    state, text = _read_access_file(folder)
    if text is None:
        # `corrupt` here is bytes that do not decode. NOT "absent": something
        # is there. Reading that as absent made a file of random bytes
        # silently equivalent to no file at all, while `_load` called the same
        # case corrupt.
        return state, None, None
    try:
        data: dict[str, object] = tomllib.loads(text)
    except ValueError:
        return "corrupt", None, text

    declared = DECLARATIVE_KEYS & data.keys()
    if not declared:
        return "foreign", None, text
    if EXECUTABLE_KEYS & data.keys():
        return "forbidden", None, text

    profile = data.get("profile")
    return (
        "ok",
        Access(
            profile=profile if isinstance(profile, str) else None,
            share=_strings(data.get("share"), "share") or (),
            share_rw=_strings(data.get("share_rw"), "share_rw") or (),
            args=_strings(data.get("args"), "args") or (),
            ports=_ports(data.get("ports"), "ports") or (),
        ),
        text,
    )


def _port_range(value: object, profile: str) -> tuple[int, int] | None:
    """``allow_folder_ports = [lo, hi]``: the ports a FOLDER may name.

    A range rather than a list, because the point is to reserve a block
    nothing else listens on and let a folder pick within it. Absent means a
    folder may name none, which is the default and the safe one: a folder
    that could name any port could name the one the unsandboxed agent is
    listening on, and the sandbox would hand it over.

    This key is read only from the user config. It is the bound; a bound a
    folder could widen is not one.
    """
    if value is None:
        return None
    ports = _ports(value, "allow_folder_ports")
    if ports is None or len(ports) != 2 or ports[0] > ports[1]:
        raise ConfigError(
            f"profile {profile!r}: 'allow_folder_ports' must be [low, high], "
            f"two port numbers with low <= high"
        )
    return (ports[0], ports[1])


def _grants_file(value: object, profile: str) -> Path | None:
    """``grants_file = "..."``: where this profile's `Grant` is written down.

    Expanded for ``~`` and nothing else. No shell variables, same as every
    other template in this module, and no resolution against the archive:
    this names a file on the trusted side of the split, and a relative one
    would mean a different file depending on where `g agent` was run.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ConfigError(f"profile {profile!r}: 'grants_file' must be a path")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ConfigError(
            f"profile {profile!r}: 'grants_file' must be an absolute path, "
            f"or a relative one names a different file per launch"
        )
    return path


def default_profile_name(data: Mapping[str, object]) -> str | None:
    """The user config's ``default``, if it names one."""
    value = data.get("default")
    if value is not None and not isinstance(value, str):
        raise ConfigError("'default' must be a string")
    return value


def select_profile(data: Mapping[str, object], name: str) -> Profile:
    """One profile out of the user config, or ConfigError saying why not.

    ``command`` is the only required key: a profile that cannot say what to run
    is not a profile, and catching it here beats an ENOENT from the exec.
    """
    table = data.get("profile")
    if not isinstance(table, dict):
        raise ConfigError("no [profile.*] tables are defined")
    entry = table.get(name)
    if not isinstance(entry, dict):
        known = ", ".join(sorted(key for key in table if isinstance(key, str))) or "none"
        raise ConfigError(f"unknown profile {name!r}; defined: {known}")

    command = _strings(entry.get("command"), "command")
    if not command:
        raise ConfigError(f"profile {name!r} has no 'command' (a non-empty list of strings)")

    for flag in ("exec", "allow_folder_args"):
        if flag in entry and not isinstance(entry[flag], bool):
            raise ConfigError(f"{flag!r} must be true or false")
    replace = entry.get("exec")
    allow_args = entry.get("allow_folder_args")
    return Profile(
        name=name,
        command=command,
        share_args=_strings(entry.get("share_args"), "share_args") or (),
        share_rw_args=_strings(entry.get("share_rw_args"), "share_rw_args") or (),
        env=_str_map(entry.get("env"), "env") or {},
        replace_process=replace if isinstance(replace, bool) else True,
        allow_folder_args=allow_args if isinstance(allow_args, bool) else False,
        port_args=_strings(entry.get("port_args"), "port_args") or (),
        folder_ports=_port_range(entry.get("allow_folder_ports"), name),
        grants_file=_grants_file(entry.get("grants_file"), name),
    )


def resolve(
    user: Mapping[str, object],
    access: Access | None,
    profile: str | None = None,
    shares: Sequence[str] = (),
    shares_rw: Sequence[str] = (),
    args: Sequence[str] = (),
    ports: Sequence[int] = (),
) -> Resolution:
    """Settle user config, folder config and command line into one answer.

    Precedence for the profile is lowest to highest: the user config's
    ``default``, then the folder's ``profile``, then an explicit override.
    Whoever is closest to the keyboard wins, and a folder can only redirect to
    a profile its owner already defined -- `select_profile` is what refuses an
    invented one.

    Shares CONCATENATE rather than replace, folder first. A folder asking for
    one more shared path should not silently drop the ones already established,
    and `--with` on the command line is an addition by its nature: there is no
    spelling of it that means "and drop the others", which is the right default
    for a flag that widens access.

    Nothing here resolves a share to a path. These are still whatever was
    written -- an archive ID, usually -- because selector resolution belongs to
    the command layer, which owns the archive root this module knows nothing
    about.
    """
    chosen = profile or (access.profile if access else None) or default_profile_name(user)
    if not chosen:
        raise ConfigError(
            f"no profile to launch: none given, none in {ACCESS_NAME}, and no 'default' in {USER_CONFIG_NAME}"
        )
    folder = access or Access()
    return Resolution(
        profile_name=chosen,
        shares=(*folder.share, *shares),
        shares_rw=(*folder.share_rw, *shares_rw),
        args=(*folder.args, *args),
        ports=(*folder.ports, *ports),
    )


def substitute(
    template: Sequence[str],
    facts: Mapping[str, str],
    shared: str | None = None,
    port: int | None = None,
) -> list[str]:
    """Expand placeholders, one element at a time, one pass, closed set.

    Substitution produces argv ELEMENTS and never a string anybody re-parses, so
    no shell is involved at any point. That matters more here than in most
    tools: every folder name in this archive contains a space, and plenty carry
    brackets too.

    An unknown token raises rather than expanding to nothing. The empty
    expansion is the dangerous failure -- a share argument that silently loses
    its path does not fail, it just grants something other than what was asked
    for.
    """
    allowed = set(_FACT_TOKENS)
    values = dict(facts)
    if shared is not None:
        allowed.add("path")
        values["path"] = shared
    if port is not None:
        allowed.add("port")
        values["port"] = str(port)

    def expand(match: re.Match[str]) -> str:
        token = match.group(1)
        if token not in allowed:
            # The hint is only true of `path`. Appending it to every unknown
            # token sent whoever mistyped `{folder}` looking at share arguments.
            hint = ""
            if token == "path":
                hint = " ({path} is only valid in share arguments)"
            elif token == "port":
                hint = " ({port} is only valid in port arguments)"
            raise ConfigError(f"unknown placeholder {{{token}}}{hint}")
        return values[token]

    return [_TOKEN.sub(expand, element) for element in template]


def build_argv(
    profile: Profile,
    facts: Mapping[str, str],
    shares: Sequence[str] = (),
    shares_rw: Sequence[str] = (),
    extra: Sequence[str] = (),
    ports: Sequence[int] = (),
) -> list[str]:
    """The full argv: command, then one expansion of the share args per shared folder.

    Shares expand the template once each rather than appending a joined string,
    which is what lets the same five keys drive `--with PATH`, `-v PATH:/ro` and
    whatever the next tool wants, with this module knowing none of them.
    """
    argv = substitute(profile.command, facts)
    for path in shares:
        if not profile.share_args:
            raise ConfigError(f"profile {profile.name!r} has no 'share_args', so it cannot take shares")
        argv.extend(substitute(profile.share_args, facts, path))
    for path in shares_rw:
        if not profile.share_rw_args:
            raise ConfigError(
                f"profile {profile.name!r} has no 'share_rw_args', so it cannot take writable shares"
            )
        argv.extend(substitute(profile.share_rw_args, facts, path))
    for number in ports:
        if not profile.port_args:
            raise ConfigError(f"profile {profile.name!r} has no 'port_args', so it cannot take ports")
        argv.extend(substitute(profile.port_args, facts, port=number))
    argv.extend(extra)
    return argv


# ---------------------------------------------------------------------------
# Grants
#
# A profile says what to RUN. It does not say what the thing it runs will be
# able to reach, and for a sandbox that is the only question worth asking --
# `profile = "omp-ops-nix"` is a name, and reading it takes you to this file,
# then to whatever built the sandbox, then to that tool's source to learn that
# one flag swapped a package allowlist for the whole store.
#
# So a profile may point at a file its BUILDER wrote, stating the grant in
# plain terms, and `g agent --show` renders it. Three properties make this
# worth having rather than another thing to keep in step:
#
#   it is generated   The builder emits it from the same definition it builds
#                     the sandbox from, so adding a package changes both or
#                     neither. A hand-written one is allowed and is honest
#                     about being hand-written: nothing here can tell.
#   it cannot grant   Nothing read here reaches argv, the environment or the
#                     launch. It is displayed. A wrong file misleads, which is
#                     why the reader refuses rather than drops -- but it
#                     cannot widen anything.
#   a folder cannot   `grants_file` is an executable key. A folder that could
#     write it        name its own description could describe itself as narrow
#                     and be believed, which is worse than saying nothing.
#
# The reader is strict where `read_access` is tolerant, and the asymmetry is
# deliberate. A folder config that is not ours must be ignored, because the
# name is unreserved. A grants file is named explicitly by your own config, so
# there is no "not ours" case -- and a field dropped for being the wrong type
# would make the rendered grant NARROWER than the real one, which is the one
# direction a description must never fail in. Unknown keys are ignored, so a
# newer builder may add fields without breaking an older `g agent`.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Grant:
    """What a profile's sandbox hands over, as whatever built it declared.

    Descriptive throughout. Paths are written exactly as the builder declared
    them -- ``$HOME/.omp``, ``$GWA_SSH_AUTH_DIR`` -- because that is what is
    auditable; expanding them here would invent a resolution nothing performs.

    The three ``*_slots`` counts are the ceiling a launch fills: a sandbox
    declares a fixed number of share and port slots when it is built, and
    `Resolution` says how many this launch spends. Showing both is the point --
    "2 of 3" is a fact about the grant that neither half knows alone.
    """

    sandbox: str = ""
    #: ``closure`` (only the packages below are reachable) or ``whole`` (every
    #: path in the store is). Free text otherwise, rendered as written.
    store: str = ""
    network: str = ""
    packages: tuple[str, ...] = ()
    read: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    masked: tuple[str, ...] = ()
    ports: tuple[int, ...] = ()
    share_slots: int = 0
    share_rw_slots: int = 0
    port_slots: int = 0
    #: Free-text lines the builder wanted shown with the grant: the things a
    #: path list cannot say, like which of these arrive through a forwarded
    #: agent socket rather than as a readable key.
    notes: tuple[str, ...] = ()


def _count(value: object, key: str) -> int:
    """A non-negative integer field, 0 if absent, ConfigError otherwise.

    Booleans are rejected for the reason `_ports` rejects them: `isinstance(
    True, int)` is true in Python, so ``share_slots = true`` would otherwise
    read as one slot.
    """
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigError(f"{key!r} must be a count (0 or more)")
    return int(value)


def _text(value: object, key: str) -> str:
    """A string field, empty if absent, ConfigError otherwise."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{key!r} must be a string")
    return value


def read_grants(path: Path) -> tuple[str, Grant | None, str | None]:
    """A profile's grants file: ``absent`` / ``corrupt`` / ``ok``.

    The third element is why, and only when ``corrupt``. It is returned rather
    than raised because a profile that cannot DESCRIBE itself still runs: the
    launch is governed by the sandbox and not by this file, and refusing to
    start an agent over a malformed description would be the tail wagging the
    dog. What it must never do is fail SILENTLY, so the state travels out to
    the display and is shown there instead.
    """
    state, data = _load(path)
    if state == "absent":
        return "absent", None, None
    if data is None:
        return "corrupt", None, "not readable as TOML"
    try:
        grant = Grant(
            sandbox=_text(data.get("sandbox"), "sandbox"),
            store=_text(data.get("store"), "store"),
            network=_text(data.get("network"), "network"),
            packages=_strings(data.get("packages"), "packages") or (),
            read=_strings(data.get("read"), "read") or (),
            write=_strings(data.get("write"), "write") or (),
            masked=_strings(data.get("masked"), "masked") or (),
            ports=_ports(data.get("ports"), "ports") or (),
            share_slots=_count(data.get("share_slots"), "share_slots"),
            share_rw_slots=_count(data.get("share_rw_slots"), "share_rw_slots"),
            port_slots=_count(data.get("port_slots"), "port_slots"),
            notes=_strings(data.get("notes"), "notes") or (),
        )
    except ConfigError as exc:
        return "corrupt", None, str(exc)
    return "ok", grant, None


# ---------------------------------------------------------------------------
# Approvals
#
# `.access.toml` travels with its folder, so a file read here may have been
# written on another machine, restored from a backup, or pushed by someone
# else. The capability split bounds what it can ask for; approvals are what
# make the remaining asks -- which folders to show an agent -- something a
# human saw once.
#
# The store lives OUTSIDE the archive for two reasons, either of which would
# be enough: inside, it would be writable by the agents it constrains, and it
# would sync to the remote, so approving on one machine would silently approve
# everywhere.
# ---------------------------------------------------------------------------

APPROVALS_NAME = "agent-approvals.json"
"""Under ``$XDG_STATE_HOME/gwarchive`` or ``~/.local/state/gwarchive``."""


def approvals_path() -> Path:
    """Where approvals are recorded. Read from the environment on every call."""
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "gwarchive" / APPROVALS_NAME


def digest(text: str) -> str:
    """The content fingerprint an approval is keyed on."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_approvals(store: Path | None = None) -> dict[str, dict[str, str]]:
    """Every recorded approval, or an empty mapping.

    Tolerant like the tombstone readers, and for the same reason: a corrupt
    store must not crash every launch. It reads as "nothing is approved", which
    fails CLOSED -- the next launch asks for approval again rather than
    accepting a file nobody vouched for.
    """
    path = store if store is not None else approvals_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
        for key, value in data.items()
        if isinstance(key, str) and isinstance(value, dict)
    }


def approval_state(folder: Path, text: str | None, store: Path | None = None) -> str:
    """``absent`` / ``unapproved`` / ``stale`` / ``revoked`` / ``ok``.

    Keyed on the folder's absolute path AND the content digest. A move carries
    the record to the new path (`relocate_approval`), so renaming an approved
    folder keeps its approval instead of reading as `absent` -- which is a
    blank slate, not a refusal.

    ``revoked`` is the case approval-on-change first missed: a config that was
    approved and has since been DELETED or made unreadable. Reading that as
    ``absent`` treated it as a blank slate, so removing the file fell back to
    the user's default profile with no prompt -- a profile the folder never
    chose and nobody approved for it. Disappearing is a change like any other.
    """
    record = read_approvals(store).get(str(folder.resolve()))
    if text is None:
        return "revoked" if record else "absent"
    if record is None:
        return "unapproved"
    return "ok" if record.get("digest") == digest(text) else "stale"


def approval_diff(folder: Path, text: str | None, store: Path | None = None) -> list[str]:
    """What changed since approval, as unified diff lines. Empty if nothing did.

    This is why the store keeps the approved CONTENT and not only its digest. A
    refusal that says merely "it changed" sends you off to diff it by hand, and
    the one job approvals have is that a human reads the thing.
    """
    if text is None:
        return []
    record = read_approvals(store).get(str(folder.resolve())) or {}
    return list(
        difflib.unified_diff(
            record.get("content", "").splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"{ACCESS_NAME} (approved)",
            tofile=f"{ACCESS_NAME} (now)",
        )
    )


def approve(folder: Path, text: str | None, store: Path | None = None) -> None:
    """Record the folder's config as read and accepted.

    The store is rewritten whole; see `_write_approvals` for how.
    """
    if text is None:
        raise ConfigError(f"no {ACCESS_NAME} in {folder}")
    path = store if store is not None else approvals_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    records = read_approvals(path)
    records[str(folder.resolve())] = {
        "digest": digest(text),
        "approved_at": clock.now_stamp(),
        "content": text,
    }
    _write_approvals(path, records)


def _write_approvals(path: Path, records: Mapping[str, Mapping[str, str]]) -> None:
    """Replace the store with `records`, atomically and 0600.

    Atomic because a half-written store reads as corrupt, which fails closed
    and would make every folder ask again. 0600 because the file records which
    folders you work in, and the full text of what each one asked for.

    One writer for `approve`, `relocate_approval`, `forget` and `prune`: four
    copies of this would be four places for the mode or the fsync to go
    missing, and only the copy in `approve` has a test looking at the mode.

    Every caller reads, changes and rewrites the whole mapping, and nothing
    locks it. Two at once -- an `approve` in one terminal during a `prune` in
    another -- and the later write wins. That is mostly harmless, since the
    loser's approval is asked for again or its stale record survives until the
    next prune. But an `approve` that read the store before a
    `relocate_approval` writes back its stale copy and loses the move,
    turning a `revoked` moved folder into `absent`, which launches.
    """
    # shortcut: last writer wins, so a concurrent approve can overwrite
    # relocate_approval's move and turn a revoked folder absent. Reread and
    # merge at the write, or add a lock, if concurrent writers are ever reported.
    fd, tmp_name = tempfile.mkstemp(prefix=f".{APPROVALS_NAME}.tmp-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(records, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def relocate_approval(old: Path, new: Path, store: Path | None = None) -> bool:
    """Carry a folder's approval from `old` to `new` after it moved. True if there was one.

    The store is keyed by absolute path, so a record left under the old path
    never matches again: the folder reads as `absent`, which is a blank slate,
    and one whose `.access.toml` had been deleted -- `revoked`, a refusal --
    launched on the default profile without asking. Only a move calls this;
    a copy is a new thing with no approval of its own.

    No record is a no-op, so moving an unapproved folder does not create the
    store. `new` is expected to exist, since this runs after the move.
    """
    path = store if store is not None else approvals_path()
    records = read_approvals(path)
    record = records.pop(str(old.resolve()), None)
    if record is None:
        return False
    records[str(new.resolve())] = record
    _write_approvals(path, records)
    return True


# ---------------------------------------------------------------------------
# Pruning
#
# Nothing used to remove a record. The store is keyed by absolute path, so
# every folder that was deleted left its old entry behind for good -- each
# holding the full text of a config and the name of a folder you once worked
# in. A moved folder's record travels with it (`relocate_approval`).
#
# There are three things one could prune on, and only one of them is safe.
#
#   the folder is gone        SAFE. Nothing at that path can be launched, so
#                             the record constrains nothing. `prune` does this.
#
#   the folder has no config  UNSAFE, for two separate reasons.
#                             (1) An OFFLOADED folder still exists and has had
#                             its contents removed, `.access.toml` among them.
#                             `g pull` brings them back byte for byte, and the
#                             approval should be waiting; dropped, the folder
#                             you approved last month asks again after a
#                             round trip that changed nothing.
#                             (2) A record with no config is `revoked`, and
#                             that is a REFUSAL (see `approval_state`).
#                             Dropping the record turns it into `absent`, which
#                             launches on the default profile with no prompt.
#                             Pruning on this would be an automatic way to
#                             undo the one state added to stop exactly that.
#                             So even the offload exemption does not rescue
#                             this criterion, and nothing here implements it.
#
#   a human says so           SAFE by definition. `forget` does this, and it
#                             is the only way out of `revoked` that does not
#                             involve restoring the file.
#
# Neither function may be reached from the launch path. `prune` judges a
# folder by a NAME on disk, and `forget` exists to clear a refusal; either one
# run automatically before a launch would let whoever can rename a folder, or
# delete its config, clear the record that was about to refuse them. They are
# for a command a person types.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Approval:
    """One stored approval and what has become of its folder. See `list_approvals`."""

    folder: Path
    status: str
    approved_at: str


def _folder_status(folder: Path) -> str:
    """``live`` / ``offloaded`` / ``revoked`` / ``gone`` / ``unknown`` for a recorded folder.

    Only ``gone`` is prunable, so every doubtful case lands somewhere else.

    ``gone``       nothing at that path, or something that is not a directory.
                   `lstat`, not `is_dir()`: a symlink now standing where the
                   folder was is gone too. Lookups key on the RESOLVED path, so
                   no launch through that link can ever reach this record.
    ``unknown``    the path could not be examined -- a parent that may not be
                   searched, an I/O error. `is_dir()` answers False to all of
                   those, and "could not look" must never read as "looked, and
                   it is not there": that is how a permissions hiccup would
                   empty the store.
    ``live``       the folder is there and so is a config, of any kind. Whether
                   it still matches is `approval_state`'s question. `lexists`,
                   so a symlinked config counts as present -- it is refused at
                   launch as ``unsafe``, which is not the same as revoked.
    ``offloaded``  the folder is there, the config is not, and a tombstone
                   says why. Its contents are on the remote.
    ``revoked``    the folder is there, the config is not, and nothing explains
                   it. A corrupt tombstone lands here, because `is_offloaded`
                   reads one as not offloaded; that is fine, since neither
                   status is prunable.
    """
    try:
        mode = os.lstat(folder).st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "gone"
    except OSError:
        return "unknown"
    if not stat.S_ISDIR(mode):
        return "gone"
    if os.path.lexists(folder / ACCESS_NAME):
        return "live"
    return "offloaded" if is_offloaded(folder) else "revoked"


def list_approvals(store: Path | None = None) -> list[Approval]:
    """Every stored approval with its folder's status, sorted by path.

    What a listing command needs, and what `prune` decides from -- one
    classification, so a dry run and a listing cannot disagree with the real
    thing about which records are stale.
    """
    return [
        Approval(
            folder=Path(key), status=_folder_status(Path(key)), approved_at=record.get("approved_at", "")
        )
        for key, record in sorted(read_approvals(store).items())
    ]


def forget(folder: Path, store: Path | None = None, dry_run: bool = False) -> bool:
    """Drop one folder's approval. True if there was one.

    The explicit half of pruning, and deliberately unconditional: it does not
    ask whether the folder exists, is offloaded or still has a config. A human
    asked. That makes it the way out of ``revoked`` -- "yes, I deleted that
    config on purpose" -- and it is also how a record a move carried forward
    is dropped, so the folder asks again.

    Matches the resolved path, which is what `approve` wrote, and also the
    path exactly as given. The second is for a record whose path no longer
    resolves to itself -- a parent has since become a symlink -- so that a key
    taken from `list_approvals` can always be removed. Stored keys are
    absolute, so a relative argument can only ever match by resolving.

    When there is nothing to forget the store is not written, and so not
    created either: asking about a folder must not leave a file behind.
    `dry_run` answers the same question and writes nothing.
    """
    path = store if store is not None else approvals_path()
    records = read_approvals(path)
    keys = {str(folder.resolve()), str(folder)} & records.keys()
    if not keys or dry_run:
        return bool(keys)
    for key in keys:
        del records[key]
    _write_approvals(path, records)
    return True


def prune(root: Path, store: Path | None = None, dry_run: bool = False) -> list[Approval]:
    """Drop every approval under `root` whose folder is gone. Returns what was dropped.

    `root` is the archive root, and it is REQUIRED rather than defaulted
    because it is the safety check. An archive on a volume that is not mounted
    looks, record by record, exactly like an archive whose every folder was
    deleted. So:

    - a root that is missing, is not a directory, or is EMPTY prunes nothing.
      Empty matters as much as missing: on Linux an unmounted volume leaves
      its mountpoint behind as an empty directory, which a bare `is_dir()`
      would wave through.
    - records outside `root` are left alone. They belong to some other
      archive, which this call was told nothing about and which may be the one
      that is unmounted.

    Being wrong here fails closed -- a pruned folder asks for approval again --
    but it also throws away the approved text, and with it the diff that says
    what changed since. That is worth one `iterdir`.

    Only ``gone`` is dropped; see the comment above for why a missing config is
    not enough. A dry run returns the same list and writes nothing, and so
    does a run with nothing to drop: the store is not rewritten for the sake
    of it.
    """
    try:
        base = root.resolve(strict=True)
        mounted = base.is_dir() and any(base.iterdir())
    except OSError:
        return []
    if not mounted:
        return []
    path = store if store is not None else approvals_path()
    dropped = [
        item for item in list_approvals(path) if item.status == "gone" and item.folder.is_relative_to(base)
    ]
    if dropped and not dry_run:
        gone = {str(item.folder) for item in dropped}
        _write_approvals(path, {key: value for key, value in read_approvals(path).items() if key not in gone})
    return dropped

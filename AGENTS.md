# AGENTS.md

## Project

gwarchive: a CLI for organizing files under the GWArchive naming standard, with
an rclone-backed remote sync layer. Packaged with hatchling, managed with uv;
the remote is `github.com/biosafetylvl5/gwarchive`.

```
src/gwarchive/
    __init__.py     __version__ and the package docstring. Imports no sibling.
    __main__.py     main(): the version guard, then registration, then app()
    naming.py       taxonomy, the 4 regexes, name parsing, reserved names
    clock.py        today / now_stamp / archive_stamp                    SEAM
    output.py       consoles, QUIET/VERBOSE, every emitter, die, program()
    paths.py        archive root, walking, prefix resolution, allocation
    tombstone.py    .gwarchive-offload.json read/write, tolerant JSON readers
    agentconf.py    agents.toml / .access.toml, the capability split
    external.py     rclone / zstd / pokeget / git / agent, remote checks SEAM
    forge.py        git server configuration and the Gitea API           SEAM
    destination.py  resolve_destination, the pre-flight guards, run_fs
    tarball.py      codecs, tar streaming, hashing, the version index    SEAM
    gitrepo.py      a folder's repositories: discovery, naming, push
    sync.py         staging, scratch space, retention, target resolution
    options.py      the Typer app, the root callback, 29 Annotated aliases
    commands/       structure, move, browse, agent, upload, download, stats,
                    verify, shell -- and an __init__ whose import ORDER matters
```

## Running

```sh
uv sync                    # installs the dev group
uv run gwarchive --help
uv run pytest
uv run mypy
uv run ruff check . && uv run ruff format --check .
uv run vulture && uv run typos
```

That block is the gate; keep it green at every commit. `nix develop` provides
the same environment on the 3.11 floor (`.#py312`, `.#py313` for the other CI
legs), and `nix build` builds and tests the package.

The flake builds from an allowlist (`lib.fileset.unions` in `flake.nix`), not
the whole tree, because the repo root holds a private `.gwarchive-offload.json`.
Keep it in step with the tree: a test that reads a new repo file needs that file
listed, and a listed path that no longer exists fails evaluation outright, so
`nix run github:biosafetylvl5/gwarchive` breaks. Deleting `docs/` did exactly
that. `nix.yaml` runs `nix build` in CI on every push and pull request, and
running it locally after adding, moving or deleting anything at the top level
catches it before you push.

## The two rules

Both are enforced by `tests/test_structure.py`; read its docstrings before
changing either.

**1. Imports point downward.** A module may import its own layer or below.

| Layer | Modules                                                |
| ----- | ------------------------------------------------------ |
| 0     | `naming`, `clock`, `__init__`                          |
| 1     | `output`                                               |
| 2     | `paths`, `tombstone`, `external`, `forge`, `agentconf` |
| 3     | `destination`, `tarball`, `gitrepo`                    |
| 4     | `sync`, `options`                                      |
| 5     | `commands/*`                                           |
| 6     | `__main__`                                             |

`output` is layer 1 because everything calls `die()` on it. The guard parses
imports with `ast`; a text search misfires on strings like `naming.py`'s
`".gwarchive-offload.json"`.

**2. Patched callables are imported as modules, never by name.**

| Module     | Patched                                                         |
| ---------- | --------------------------------------------------------------- |
| `clock`    | `today`, `now_stamp`, `archive_stamp`                           |
| `external` | `run_rclone`, `run_zstd`, `run_pokeget`, `run_git`, `run_agent` |
| `forge`    | `request`                                                       |
| `tarball`  | `pick_codec`, `create_archive`, `_vet_member`                   |

Write `tarball.pick_codec()`, not `from gwarchive.tarball import pick_codec`: a
from-import binds the real function, and the test double never reaches it.
Everything else in those modules may be from-imported. Calls within a seam
module resolve through its globals, so they need nothing.
`test_the_patched_set_is_complete` fails if the suite patches anything this
table omits — **add a new test double, add it there.**

The failure is silent: CI has no zstd, so a bypassed `pick_codec` patch still
returns `"tar.gz"` and every `gzip_codec` test passes with its seam dead.

## Conventions

- 4-space indent, `line-length = 110`, full annotations including `-> None`,
  tests included — so monkeypatch stand-ins cannot drift from the real
  signature.
- **Never interpolate user data into a markup string.** Use the output helpers
  or `Text(...)`; this once ate `[draft]` from folder names.
- Errors to stderr. Exit 0 success, 1 runtime failure, 2 invalid input.
- `--json` owns stdout: no spinner, no prompt, no trailing receipt.
- `cd` and `here` print only their result — bare `print()`, silent
  `sys.exit(1)` — because their stdout is substituted by `cd $(...)` and by
  shell-init's title hook. `here` also strips control characters for that hook.
- Every mutating command takes `--dry-run`, and dry-run output has the same
  shape as real output — except `init`, `create` and `mksub`, which allocate by
  scanning.
- A dry run must not predict success the real run refuses. `warn_if_taken` is
  the read-only half of `check_no_overwrite`, which deletes under `--force`.
- `program()` is what to type (hints); `launcher()` is what to execute (the
  emitted shell functions). They differ under the zipapp, which has no
  `gwarchive` on PATH.

## Things that look wrong and are not

- **`push` and `offload` are ~74% identical and stay separate**, so that `push`
  cannot delete local files. The reasoning is in `commands/upload.py`.
- **`pull` and `restore` share one body**: they drifted apart once, and three of
  four differences were bugs.
- **`clock.py` stays its own module.** It is a seam; merged into
  `naming`, rule 2 would cover a module everything from-imports.
- **`.ruff.toml` is standalone**, and a `[tool.ruff]` table in pyproject would
  be ignored silently; see the comment in `pyproject.toml`.
  `test_config_floors_agree` keeps its `target-version` matching the floor.
- **Never run `typos -w`, or typos as a pre-commit hook.**
  `.gwarchive-offload.json`, `tool_version` and `offloaded_at` are wire format,
  and `Alph` in `tests/test_browse.py` is a deliberate partial match.
- **`commands/__init__.py`'s import order is the `--help` order**, hence its
  `I001` ignore. `test_every_command_is_registered_in_help_order` guards it.
- **The version is declared three times** — `[project].version`,
  `__init__.__version__`, `uv.lock` — because commitizen needs a static literal
  and `importlib.metadata` fails inside the zipapp. `cz bump` writes all three;
  never bump by hand.

## Remote sync

`$GWARCHIVE_REMOTE` or `--remote` (repeatable on push/offload). rclone honours a
colon only in the *first* path segment, so `unraid` or `backup/nas:` would be
local directories; `validate_remote_target` refuses them with exit 2.

One compressed object per folder, a **sibling** of the mirror path, with the
codec's own extension so it stays readable without the tombstone:

```
--no-compress:  nas:archive/Project/P0001 Alpha/...loose files...
compressed:     nas:archive/Project/P0001 Alpha.20260909-101530.tar.zst
```

`offload` writes its tombstone **before** deleting, so an interruption reads as
offloaded-with-leftovers rather than a silently emptied folder.

Extraction vets every member, then writes it through directory fds opened with
`O_NOFOLLOW` rather than by path: a vetted path can be redirected by a symlink
swapped in before the write, and `tarfile`'s `filter="data"` has the same race.
Windows has no `dir_fd`, so there `_write_by_path` falls back to that filter;
`test_without_dir_fd_the_cli_imports_and_extracts_by_path` simulates it, since
no CI leg runs Windows.

### Git server

With `$GWARCHIVE_GITEA_URL` set, `push`/`offload` also push each repository in
the folder to Gitea (`forge.py` for the API, `gitrepo.py` for git). Three rules:

- **At least one rclone remote is still required**; the server is an extra copy
  and never the only one, so the rclone copy keeps `.git`.
- **Setup errors exit 2 before any transfer**, rclone included; `--no-git`
  skips every git check, so the rclone backup is always one flag away.
- **After setup, every git failure is soft in `push`** (the copy and tombstone
  go ahead, then exit 1 after the JSON) and refuses the whole batch in
  `offload`'s pre-flight.

Every local write into `.git` (the stored `gwarchive.git.repo`, `--wip`
objects) happens **before** `snapshot_manifest`: one made after it would be left
behind by the delete as a leftover. Pre-flight is read-only and runs git with
`GIT_OPTIONAL_LOCKS=0`; `external.GIT_SAFETY` stops gc, fsmonitor and hooks.

`--force-git` is not the shared `--force`: on `offload` that would read as
"force the delete". Classification never fetches: a server sha missing locally
is `unknown`, refused like `diverged`, because fetching would write into a
repository about to be offloaded. The push sends pre-flight's shas, not ref
names.

## Agents

`g agent` reads configuration and executes what it names. Two files: yours at
`$XDG_CONFIG_HOME/gwarchive/agents.toml`, and a folder's `.access.toml`.

**The folder half lives where a launched agent can write.** That is the whole
threat model. If a folder could name the command, any agent with write access
to its own project could have arbitrary argv executed as you, outside whatever
confined it, on the next launch. So keys split by capability, and
`agentconf.py` is where that is enforced:

| Kind        | Read from                     | Keys                                                                                                      |
| ----------- | ----------------------------- | --------------------------------------------------------------------------------------------------------- |
| executable  | `agents.toml` only            | `command`, `env`, `share_args`, `share_rw_args`, `exec`, `port_args`, `allow_folder_ports`, `grants_file` |
| declarative | either                        | `profile`, `share`, `share_rw`                                                                            |
| opt-in      | either, if the profile allows | `args`, `ports`                                                                                           |

**`ports` is bounded, not granted.** A folder's tests bind an ephemeral
loopback port and connect to it, so no fixed list predicts them and the folder
names its own. But the sandbox shares loopback with this machine, so a folder
free to name any port could name the one an unsandboxed agent answers on. The
profile sets `allow_folder_ports = [low, high]`; the folder picks inside it;
anything outside is refused whole rather than narrowed. A profile that says
nothing allows none. `allow_folder_ports` and `port_args` are executable keys
for the obvious reason: a bound the bounded can set is not one.

`read_access` REFUSES a folder file that oversteps rather than dropping the
key, so its author is not left believing it took effect. A file with none of
our declarative keys is `foreign` and treated as absent: the name is ordinary
and unreserved, so another tool's file must not break the command.

**`.access.toml` is deliberately outside the `.gwarchive-*` namespace.**
Members of that namespace are dropped from the loose-file path by
`RCLONE_EXCLUDES` and from the compressed path by the tar member filter,
refused again on extraction, and skipped by the offload snapshot and delete
walks in `sync.py`. This file is meant to travel with its folder;
`tests/test_agent_roundtrip.py` covers both transfer paths. Renaming it into
that namespace would silently stop it syncing, and only on someone else's
machine.

Because it travels, it may have been written elsewhere, so **approvals are not
optional**. States are `absent` / `unapproved` / `stale` / `revoked` / `ok`.
`revoked` is the one that is easy to miss: a config that was approved and has
since been deleted or made unreadable is a CHANGE, not a blank slate —
without it, deleting the file was the one edit needing no approval. The store
lives outside the archive, or it would be writable by what it constrains and
would sync.

**A record is pruned only when its FOLDER is gone, never when its config is.**
The store is keyed by absolute path, so a deleted folder leaves a record
behind. A MOVED folder carries its record with it: `relocate_approval` runs
after a real `mv`, `rename` or `oldify` (never on a dry run or a copy), because
leaving the record behind turns an approved folder -- and a `revoked` one,
which is a refusal -- into `absent`. `agentconf.prune(root)` drops records
whose folder is gone and `agentconf.forget(folder)` drops one on request;
`g approvals --prune` and `g approvals --forget` are what call them. "No
`.access.toml`" is not a reason, twice over: an offloaded folder has had its
config removed and `g pull` brings it back, and a record without a config is
`revoked` — drop the record and the refusal becomes `absent`, which launches.
`prune` also
refuses a root that is missing or EMPTY, because an unmounted archive looks
like one whose every folder was deleted. Neither may run on the launch path:
both clear the record that was about to refuse. `list_approvals` classifies
each record (`live` / `offloaded` / `revoked` / `gone` / `unknown`) and only
`gone` is prunable.

**`.access.toml` is opened once, and everything is asked of that descriptor**
(`_read_access_file`): `O_NOFOLLOW` refuses a symlink in the open itself,
`fstat` supplies the type and the mode, and the text is read from the same
descriptor. Do not put a `Path.is_file()` or `is_symlink()` back in front of
it — a check of the NAME describes whatever the name pointed at then, in a
directory the agent can write. `O_NONBLOCK` is there for a FIFO of that name,
which would otherwise hang every launch in the folder.

**A profile may describe what it grants, and the description cannot grant.**
`grants_file` points at a TOML file its BUILDER wrote -- `meridian.nix`
generates one per sandbox from the same attrset it builds the sandbox from, so
adding a package changes both or neither. `--show` renders it with this
launch's shares and ports marked and the slots counted against their ceiling;
`--json` carries it under `grant`. The reader is strict where `read_access` is
tolerant, and the asymmetry is the point: a folder file that is not ours must
be ignored because the name is unreserved, while a grants file is named by
your own config, so a field dropped for being the wrong type would render the
grant NARROWER than it is -- the one direction a description must never fail
in. Unknown keys are ignored, because the generator and the reader ship
separately. `absent` and `unset` are different states and stay that way: a
profile with nothing to say is not one that lost its description, and the
second gets a line at every launch.

Three rules the command keeps, each of which has already been broken once:

- **`--json` resolves without launching.** An agent would write over the JSON
  the moment it started. For the same reason the stale diff is suppressed
  there, and `--approve` refuses `--json` and `--quiet` outright rather than
  approving something nobody saw.
- **Every refusal happens before the exec**, cheapest first, because
  `run_agent` replaces the process and nothing after it runs.
- **Resolve the binary to an ABSOLUTE path before handing it over**, and
  search only absolute `PATH` entries. `run_agent` chdirs into the folder, so
  a bare name re-resolves inside a directory the agent can write; and
  `shutil.which` returns the PATH entry that matched, so a relative one —
  `bin`, `.`, an empty element — resolves against a cwd that is the folder
  itself whenever `g agent` is run from inside it. Absolute entries inside the
  archive are dropped too, matched BOTH as spelled and after resolution, so a
  symlinked `<folder>/.venv/bin` pointing outside is dropped as well —
  `uv run` or a venv puts it first — and `realpath` is used rather than
  `resolve()`, which raises on a symlink loop under 3.11 and 3.12. The child
  gets that filtered PATH unless the profile sets its own, falling back to
  `os.defpath` when nothing survives, so its `#!/usr/bin/env` lookups cannot
  land in the folder either. A binary that itself resolves inside the archive
  is refused, as is a `command` that is its own relative path (`./tool`).

`gwarchive` is deliberately absent from `allowedPackages`: it resolves
`GWARCHIVE_BASE` first, so every scanning command dies inside the sandbox.
`/tmp` is not an `rwDir` either — seatbelt matches resolved paths and `/tmp`
is a symlink, so declaring it grants nothing.

Three questions this feature left open, now decided:

- **`--with` takes a path, but it must name ONE folder.** A path is
  accepted because the folder selector already takes one and the inconsistency
  was just a worse error message. It must be inside the archive, exactly two
  components below the root — a category and a numbered folder — with no
  syntactic ancestor that is itself a folder or inside one. Judged by inode,
  that second half matters because `parts_below` follows symlinks: a folder
  holding `vendor -> <archive root>` made `<folder>/vendor/Project/P0002`
  read as a plain folder, and the check counts components rather than matching
  the category by string, so a category typed in another case is caught too.
- **No per-profile `cwd`.** A profile could name where to start the agent, but
  that decouples where it runs from what was granted, and those being the same
  thing is the point. `{folder}` covers what is in sight; nothing has wanted
  the other yet.
- **No config anywhere refuses; it does not fall back to `$SHELL`.** A shell
  appearing where an agent was asked for reads as a broken launch, and this
  command is about being explicit regarding what runs. The refusal names the
  file to write, because a first run should not have to guess.

**`conftest.never_really_exec` is load-bearing.** Without it a command test
that reaches a launch calls the real `os.execvpe`, which REPLACES the pytest
process; `echo` exits 0, so the run looks like a pass with a few dots and no
summary. The suite went green with the approval gate broken that way. Tests
that mean to observe a launch patch `external.run_agent`, which shadows it.

## Testing

- The autouse `isolate` fixture points `$GWARCHIVE_BASE` at a tmpdir and clears
  every `GWARCHIVE_*` variable by prefix, so no test reaches a real archive or
  inherits a developer's settings.
- `conftest.py` imports `gwarchive.commands`, so one test file runs alone.
- `tests/test_git.py` runs real git with `GIT_CONFIG_GLOBAL=/dev/null`, bare
  repositories as the server, and a fake `forge.request` as the API.
- Assert against `--json`, not rendered tables. A fixture sets `COLUMNS=200`
  and the table assertions depend on it.

## CI

- `tests.yaml`: 3.11.0/3.11/3.12/3.13 with `uv sync --locked`, plus a weekly
  unpinned canary.
- `static.yaml`: ruff, ruff-format, mypy, vulture and typos as separate jobs.
- `smoke.yaml`: the install, not the behaviour.
- `build.yaml`: wheel, sdist and `g.pyz`.
- `ci-pipeline.yaml` ("Check Code"): every pre-commit hook, then `cz check` from
  `COMMITIZEN_START_REV`.
- `package-and-publish.yaml`: publishes to PyPI on a GitHub release, by trusted
  publishing. PyPI pins that filename and the `pypi` environment; renaming
  either breaks releases. It also attaches `g.pyz`, six PyInstaller binaries
  (`scripts/build_binary.py`; linux/macos/windows × x86_64/arm64) and
  `SHA256SUMS` to the release. Dispatched from a branch it builds and tests
  everything and publishes nothing.
- A binary is `sys.frozen`: `program()` hints with its own name and
  `launcher()` returns the binary itself, since it has no `-m`.

Use `UV_LOCKED`, not `UV_FROZEN`: uv rejects `UV_FROZEN` alongside `--locked`,
and `--locked` also catches a lock out of step with `pyproject.toml`. Pin
`astral-sh/setup-uv` to a full tag; it publishes no floating major tags.
Prefer a pytest check to a CI check — pytest runs everywhere.

`default_install_hook_types` in `.pre-commit-config.yaml` is load-bearing:
without it `pre-commit install` skips the commit-msg stage and commitizen
validates nothing. New cspell words go in `cspell.config.yaml`. Locally, `act`
needs `--artifact-server-path` for `build.yaml`'s `upload-artifact` step.

Releasing: `cz bump`, push the commit and tag, then `gh release create vX.Y.Z`.
The release, not the tag, triggers `package-and-publish.yaml`.

## Related documents

- `CHANGELOG.md` / `changelog/` — brassy fragments. brassy owns the release
  notes; commitizen owns only the version and the tag.

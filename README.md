# gwarchive

A command-line tool for organizing folders under the GWArchive naming standard.

Five categories, each a directory, each with a letter:

| Letter | Directory   | For                             |
| ------ | ----------- | ------------------------------- |
| `P`    | `Project`   | active work with an end         |
| `R`    | `Recurring` | work that comes back            |
| `M`    | `Material`  | reference that is not a project |
| `A`    | `Archive`   | finished, kept                  |
| `O`    | `Old`       | retired, date-stamped           |

Folders are named `P0001 Descriptor`, subfolders `P0001.01 Descriptor`, and
retired folders `YYYY-MM-DD-P0001-Descriptor`.

**A prefix is a permanent identifier**: allocated once, never reissued, and
kept across category moves, so `P0001` stays `P0001` in `Archive`. A copy gets
a fresh one. There is no index; the filesystem is the source of truth.

## Install

```bash
uv tool install gwarchive
```

Or run `g.pyz`, a self-contained zipapp, with no install:

```bash
./g.pyz --help
```

Or, with no Python at all, download the executable for your platform from the
[latest release](https://github.com/biosafetylvl5/gwarchive/releases/latest):
`gwarchive-linux-x86_64`, `gwarchive-linux-arm64`, `gwarchive-macos-arm64`,
`gwarchive-macos-x86_64`, `gwarchive-windows-x86_64.exe` or
`gwarchive-windows-arm64.exe`. `SHA256SUMS` sits beside them.

```bash
curl -LO https://github.com/biosafetylvl5/gwarchive/releases/latest/download/gwarchive-linux-x86_64
chmod +x gwarchive-linux-x86_64
./gwarchive-linux-x86_64 --help
```

## Use

```bash
gwarchive init                        # create the five category directories
gwarchive create P "Thesis draft"     # -> Project/P0001 Thesis draft
gwarchive mksub P1 "Figures"          # -> Project/P0001 Thesis draft/P0001.01 Figures
gwarchive list P                      # a table, or --json
gwarchive find thesis                 # exits 1 on no match, so it composes like grep
gwarchive mv P1 Archive               # the prefix comes along
gwarchive mv P1.1 P2                  # a subfolder prefix works as source or destination
gwarchive oldify P1                   # retire into Old/ with today's date
gwarchive verify                      # audit the whole tree
```

Every mutating command takes `--dry-run`, whose output matches the real run's
(`Would move` vs `Moved`).

### Shell navigation

```bash
eval "$(gwarchive shell-init)"
gcd P1        # cd to the folder with that prefix, wherever it now lives
gcd P1.1      # cd to its subfolder P0001.01 (gcd p99.82 works too)
gcd P         # cd to a category directory (also: gcd project)
gwarchive here   # the folder you're in, short: P28:GWArchive
```

`shell-init` also sets the terminal title from `here` at each prompt:

| Where you are                           | Title                                             |
| --------------------------------------- | ------------------------------------------------- |
| `Project/P0028 GWArchive/src/...`       | `P28:GWArchive`                                   |
| `Project/P0028 GWArchive/P0028.01 Docs` | `P28:GWArchive` (`here --deepest`: `P28.01:Docs`) |
| `Old/2026-01-05-P0001-Beta`             | `Old:Beta`                                        |
| `Project/`                              | `G:Project`                                       |
| the archive root                        | `G:`                                              |
| anywhere else                           | the directory name                                |

It runs only when the directory changes, and not on `TERM=dumb`. Put the `eval`
after any prompt framework that sets titles (oh-my-zsh does), or pass
`--no-title`.

### Remote sync

Backed by [rclone](https://rclone.org); set `$GWARCHIVE_REMOTE` or pass
`--remote`:

```bash
gwarchive push P1        # upload, keep the local copy
gwarchive offload P1     # upload, delete locally, leave a tombstone
gwarchive pull P1        # fetch back
gwarchive restore P1     # fetch back and clear the tombstone
gwarchive restore P1 --keep-local   # clear the tombstone, fetch nothing
```

An offloaded folder keeps its name on disk while its bytes live on the remote.
Its tombstone, `.gwarchive-offload.json`, is also the version index; the remote
is never listed.

`push` refuses a folder marked offloaded that still holds local files (pulled
then edited, or an interrupted `offload`). `restore --keep-local` resolves it
from disk; `restore` fetches the remote's copy over it.

`pull` and `restore` ask once before overwriting local files. `-y`/`--yes`
skips the prompt; `--json` without `--yes` refuses instead.

Each folder is pushed as one `tar.zst` (`tar.gz` without `zstd`) beside its
mirror path. Even without the tombstone it is a plain archive:
`zstd -d < x.tar.zst | tar -tvf -`.

### Git server

With `$GWARCHIVE_GITEA_URL` set, `push` and `offload` also copy every git
repository inside the folder to a Gitea or Forgejo server, as private
repositories named after the folder's prefix (`lab/p0001--src--tool`). The
rclone copy still holds the whole folder, `.git` included; the server is an
extra, browsable copy.

```bash
gwarchive push P --dry-run   # the status view: what each repository would send
gwarchive push P --wip       # also push uncommitted work, as wip/<host>
gwarchive push P --no-git    # the rclone copy alone
```

- **`push` never loses its backup to the server.** If the server is down or a
  repository fails, the rclone copy and the tombstone still happen, and the
  run exits 1 at the end with the complete `--json`.
- **`offload` deletes only when every destination succeeded.** Any refused
  branch or git error refuses the whole batch before anything is transferred.
- **Classification never fetches.** A server commit this repository has never
  fetched is *unknown* and refused like a diverged branch. A branch that stays
  refused makes every nightly `push` exit 1. The ways out: reconcile it, skip
  the repository with `git config gwarchive.git.skip true`, or `--force-git`.
  In a scheduled job `--force-git --yes` also overwrites every unknown ref,
  which is anything another machine pushed to the copy since this repository
  last fetched.
- `--wip` includes untracked files that are not gitignored, such as `.env`.
- Concurrent runs on one folder are not prevented: the tombstone is
  last-writer-wins, while server refs stay safe through `--force-with-lease`.
- Over ssh the timeout detects a dead peer, not a live server that stops
  reading, so a hung receive-pack can still stall a push.

### Agents

`gwarchive agent` starts a configured program in a folder. It knows nothing
about any particular agent: a profile is an argv template, so the same keys
drive a sandbox wrapper, a container, or something not written yet.

Profiles live in `~/.config/gwarchive/agents.toml`:

```toml
default = "sandboxed"

[profile.sandboxed]
command       = ["omp-sandboxed"]
share_args    = ["--with", "{path}"]      # repeated once per shared folder
share_rw_args = ["--with-rw", "{path}"]
env           = { GWARCHIVE_PROJECT = "{id}" }

[profile.container]
command    = ["docker", "run", "--rm", "-v", "{folder}:/work", "-w", "/work", "img"]
share_args = ["-v", "{path}:/share:ro"]
```

Placeholders: `{folder}` `{name}` `{id}` `{category}` `{base}`, plus `{path}`
inside the share templates. They expand into argv elements, never a string
anybody re-parses, so a folder name with a space or a `;` is just a name.

```bash
gwarchive agent P0104                  # launch, scoped to that folder
gwarchive agent P0104 --with P0097     # also show it another folder, read-only
gwarchive agent P0104 --with-rw P0033  # ...writable
gwarchive agent P0104 -- --model opus  # everything after -- goes to the agent
gwarchive agent --show                 # the resolved plan, and the folder's config
gwarchive agent P0104 --json           # resolve and print; deliberately does NOT launch
```

A folder may carry its own `.access.toml`:

```toml
profile = "sandboxed"
share   = ["P0097", "M0011"]
```

**A folder cannot say what runs.** `command`, `env`, the share templates and
`grants_file` are read only from your own config. A folder may choose among profiles you
already trust and name folders to share — nothing else. `args` reaches argv,
so it needs `allow_folder_args = true` on the profile.

That file travels with the folder on `push` and `pull`, which is why it is
*not* in the `.gwarchive-*` namespace. It may therefore arrive from another
machine, so it must be approved before it takes effect:

```bash
gwarchive agent P0104 --show      # read it
gwarchive agent P0104 --approve   # record it
```

Any later change asks again, including deletion — a config that was approved
and has since vanished is a change, not a blank slate. Approvals are recorded
under `$XDG_STATE_HOME`, outside the archive, keyed by path and content: `mv`
a folder and it asks once more.

- **`gwarchive agent` is not a sandbox.** It starts what the profile names. If
  that command confines the agent, the agent is confined; if not, not.
- The unit is a *folder*: three levels down inside a project still means that
  project. `--with` takes a prefix or a path, but only inside the archive.
- With no `agents.toml` it refuses rather than dropping you into a shell.
- `--json` and `--dry-run` resolve without launching. An agent would write
  over the JSON the moment it started.
- `--approve` refuses `--quiet` and `--json`, because approving means a human
  read the thing.
- Launching replaces this process, so every check happens first and nothing
  runs afterwards.

#### What a profile actually grants

Since this is not a sandbox, the profile name is all a folder gets to see —
and a name says nothing. So a profile may point at a file its *builder* wrote,
stating the grant in plain terms, and `--show` renders it:

```toml
[profile.sandboxed]
command     = ["omp-sandboxed"]
grants_file = "/etc/profiles/per-user/you/share/gwarchive/omp-sandboxed.grants.toml"
```

```toml
# written by whatever builds the sandbox, from the same definition
sandbox        = "omp-sandboxed-ops-nix"
store          = "whole"            # or "closure"
network        = "outbound; host-local ports denied except those below"
packages       = ["git", "nix", "ripgrep"]
read           = ["$HOME/.ssh/known_hosts", "$GWA_SSH_AUTH_DIR"]
write          = ["$HOME/.omp", "$HOME/.cache/nix"]
masked         = ["$HOME/.omp/run"]
ports          = [3456, 27224]
share_slots    = 3
share_rw_slots = 2
port_slots     = 4
notes          = ["ssh goes through your forwarded agent"]
```

`--show` prints that with this launch's shares and ports marked, and counts
the slots used against their ceiling, so `read 1/3` says whether one more
`--with` will be refused. `--json` carries the same under `grant`.

Three things make it worth having rather than another file to keep in step:

- **It is generated.** The builder emits it from the definition it builds the
  sandbox from, so adding a package changes both or neither. A hand-written
  one is allowed; nothing here can tell.
- **It cannot grant.** Nothing read from it reaches argv, the environment or
  the launch. A missing or malformed one still launches — and says so, because
  a profile that promises a description and has lost it is worth a line.
- **A folder cannot write it.** `grants_file` is an executable key. A folder
  able to name its own description could describe itself as narrow and be
  believed, which is worse than saying nothing.

## Exit codes

| Code | Meaning                                                                      |
| ---- | ---------------------------------------------------------------------------- |
| `0`  | success                                                                      |
| `1`  | runtime failure — not found, ambiguous prefix, refused overwrite, no matches |
| `2`  | invalid input — a bad category, a bad date, a malformed `--remote`           |

Errors go to stderr. Under `--json`, stdout carries only the JSON.

## Environment

| Variable             | Effect                               |
| -------------------- | ------------------------------------ |
| `GWARCHIVE_BASE`     | archive root (default `~/gwarchive`) |
| `GWARCHIVE_REMOTE`   | default rclone target                |
| `GWARCHIVE_CODEC`    | force `zstd` or `gzip`               |
| `GWARCHIVE_COMPRESS` | default for `--no-compress`          |
| `GWARCHIVE_KEEP`     | archived copies retained per remote  |
| `GWARCHIVE_POKEMON`  | sprite for `clears`                  |

The git server (see [Git server](#git-server)):

| Variable                    | Effect                                                                 |
| --------------------------- | ---------------------------------------------------------------------- |
| `GWARCHIVE_GITEA_URL`       | API base, e.g. `https://git.example.org`; unset, there is no git step  |
| `GWARCHIVE_GITEA_OWNER`     | the organization or user the copies go in                              |
| `GWARCHIVE_GITEA_TOKEN_CMD` | a command printing the API token, e.g. `pass show gitea`               |
| `GWARCHIVE_GITEA_GIT`       | push URL template, e.g. `ssh://git@host:2222/{owner}/{repo}.git`       |
| `GWARCHIVE_GITEA_TIMEOUT`   | seconds, default `60`: a total for API calls, a stall limit for pushes |

## Development

```bash
uv sync                  # installs the dev group
uv run pytest
uv run mypy
uv run ruff check . && uv run ruff format --check .
```

With Nix: `nix develop`, or `nix run github:biosafetylvl5/gwarchive -- --help`
to try it. Commits follow
[Conventional Commits](https://www.conventionalcommits.org/);
`pre-commit install` adds the check. Contributor notes are in
[AGENTS.md](AGENTS.md).

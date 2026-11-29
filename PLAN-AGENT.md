# `g agent` — launching a configured agent in a folder

A plan for `gwarchive` to start an agent in a folder from a config file, with no
knowledge of which agent, sandbox or stack is in use.

Tracked on the branch while the work is in flight, like `PLAN-GIT.md`, and
droppable once it has landed. Facts marked **[verified]** were checked
against the tree on 2026-11-29.

---

## 1. What this is, and what it is not

`g agent` resolves a folder, reads a config, builds an argv, and executes it.
That is the whole feature.

It is **not** a sandbox, and it must not grow opinions about one. Sandboxing
is something a configured command happens to do — `omp-sandboxed` here, but
equally `claude`, `codex`, `docker run`, `bwrap`, or a bare shell. The moment
`gwarchive` knows the name of a specific agent or a specific isolation tool,
this feature has failed its brief. The only vocabulary it owns is *folder*,
*profile*, *shared folder*, and *argv*.

The generalization test to hold it to: **this must be able to launch an agent
nobody has written yet, configured by someone who has never read this
repository.**

---

## 2. The constraint that shapes everything

**The config lives in a directory the agent can write to.**

If `g agent` reads an argv out of the folder and runs it, then any agent with
write access to its own project can rewrite that argv and have it executed,
as you, outside whatever confinement it was under, on the next launch. The
tool would become a privilege-escalation primitive wearing a config file.

This is not hypothetical: `agent-sandbox.nix`'s own security notes call out
the same shape — an agent editing the `flake.nix` that defines next session's
sandbox — and recommend making that file unwritable.

Two mitigations, applied together. Neither is sufficient alone.

### 2.1 Split by capability, not by file

Config is divided into two kinds of statement:

| Kind | May appear in | Rationale |
| --- | --- | --- |
| **Executable** — `command`, `env`, `share_args`, `exec` | user config only (`~/.config/gwarchive/agents.toml`) | Defines what runs. Never read from inside the archive. |
| **Declarative** — `profile`, `share`, `share_rw`, `args` | folder config *and* user config | Chooses among what the user already defined, and names data. |

So a folder config can say *"use the `sandboxed` profile and also show it
P0097"*. It cannot say *"run `/bin/sh -c curl … | sh`"*. An agent that
rewrites its own config can, at worst, select a different profile its owner
already trusts, and name extra folders — which is the next mitigation's job.

This is the load-bearing decision. It is what makes a project-local config
safe enough to be worth having.

### 2.2 Approval on change, direnv-style

Even declarative statements can surprise: `share = ["P0001", …]` listing every
project is a quiet exfiltration channel from one agent's workspace to
another's.

So: `g agent` refuses a folder config it has not seen before, or one whose
contents changed since approval, and prints what changed.

```
g agent                 # refuses: .access.toml is not approved
g agent --show          # prints the resolved plan and the diff since approval
g agent --approve       # records the hash
```

Approvals live **outside the archive**, in
`~/.local/state/gwarchive/agent-approvals.json`, keyed by absolute path and
content hash. Inside the archive they would be rewritable by the thing they
constrain, and they would sync to the remote, which is wrong on both counts.

`--approve` is a separate invocation and never implied by `--yes`. The whole
value is that a human reads the thing once.

### 2.3 Cheap structural checks

Refuse, with exit 2, when `.access.toml` is a symlink, is writable by group or
other, or resolves outside the folder. These cost nothing and close the dull
attacks.

---

## 3. Where the config lives

### User config — `~/.config/gwarchive/agents.toml`

Honours `$XDG_CONFIG_HOME`. Holds profiles, including every executable
statement. This is the only file that can introduce a command.

### Folder config — `.access.toml`, and it travels

**Decided.** A dotfile in the project, deliberately *outside* the
`.gwarchive-*` namespace, so it syncs with the folder by every path and needs
no special-casing anywhere. **[verified]** `_reserved_member(".access.toml")`
is `False` and `RCLONE_EXCLUDES` covers only the tombstone and `.gwarchive-*`,
so the leading dot costs nothing: a plain dotfile travels like any other file.

The name says what the file is for. What a folder may declare is which
folders an agent is shown — access, not behaviour — and the capability split
in §2.1 is exactly that boundary. A file called `.access.toml` that tried to
set `command` would be lying about itself, which is a small but real reason
the split is easy to remember.

The reasoning is worth keeping, because the obvious name —
`.gwarchive-agent.toml`, matching the tombstone — is the wrong one, and
wrong in a way that only shows up on another machine.

**[verified]** `.gwarchive-*` is the tool's *metadata namespace*, and it is
enforced in three independent places, not one:

| Where | What it does |
| --- | --- |
| `external.py:34` | `RCLONE_EXCLUDES` drops it from the loose-file rclone path |
| `tarball.py:168` | the tar filter returns `None`, pruning the member — and a whole subtree — from the compressed path |
| `sync.py:399-439` | the staging walk skips it entirely |

The gate is `naming._reserved_member` — note the underscore; it is private,
and its job is the metadata namespace that keeps an archive we did not write
from unpacking surprises, not folder-name validation.

So a `.gwarchive-`-prefixed config would be comprehensively **local-only**:
stripped on push, absent on pull, by three deliberate mechanisms backed by a
documented rule. An earlier draft of this plan proposed narrowing
`RCLONE_EXCLUDES` to let it sync. That is withdrawn: it would have fixed one
layer of three and left the compressed path silently dropping the file, which
is the worst of both outcomes.

Hence a name outside that namespace. Both sync paths then carry it like any
other project content, which is what we want: the config describes how to
work on this project — a property of the project, not of this laptop — so a
pulled folder should arrive ready to work.

### What travelling commits us to

Two consequences follow, and both are load-bearing rather than incidental.

**Approval-on-change (§2.2) stops being optional.** A config that travels is a
config that can arrive from another machine, from a restored backup, or from a
folder someone else pushed. The threat model is no longer only "an agent
rewrote its own config" but "this config was not necessarily written here".
Approvals are what make that safe, so they ship in the same release as
`.access.toml` support, not after it.

**It is unprotected by the reserved namespace**, which is the price of
travelling. A collision is unlikely — `.access.toml` is a far less common name
than `agent.toml` would have been, which is most of the point of the rename —
but unlikely is not never, and the failure would be baffling. So parsing fails
*soft*: a file with no `profile` key and no recognised table is treated as
absent rather than as an error, so `g agent` does not break in a folder that
merely happens to carry the name. The docs should still say the name is
claimed.

**A hidden file is slightly worse for the one job approvals have.** The whole
value of `--approve` is that a human reads the thing once; a dotfile is easier
to skim past in a pulled folder. `--show` should therefore print the config's
contents, not merely its path and hash, so approving never requires going and
finding the file first.

Add a test that a pushed-and-pulled folder still has its `.access.toml`,
because that behaviour is invisible until someone pulls on another machine —
and it is exactly what would regress if the blanket `.gwarchive-*` rule were
ever widened to catch more names.

### Precedence

Lowest to highest: user config → folder config → command-line flags. Merging
is per-key replace, except `share`/`share_rw`, which concatenate — a folder
asking for an extra shared path should not silently drop one the user config
established. Command-line `--with` always appends.

No category-level or archive-root-level config. It is a layer nobody asked
for, and every layer is another place to look when the answer surprises you.

---

## 4. The config format

TOML. **[verified]** `tomllib` is in the standard library from 3.11, which is
this project's floor, and **[verified]** the tree currently parses no config
format at all (no `tomllib`, `tomli`, `configparser` or `yaml` anywhere in
`src/`), so this adds a parser without adding a dependency. The runtime deps
are `typer` and `rich` and should stay that way.

### User config — `~/.config/gwarchive/agents.toml`

```toml
default = "sandboxed"

[profile.sandboxed]
command    = ["omp-sandboxed"]
share_args = ["--with", "{path}"]        # repeated once per shared folder
share_rw_args = ["--with-rw", "{path}"]
env        = { GWARCHIVE_PROJECT = "{id}" }

[profile.plain]
command = ["omp"]

[profile.container]
command    = ["docker", "run", "--rm", "-it", "-v", "{folder}:/work", "-w", "/work"]
share_args = ["-v", "{path}:/share/{name}:ro"]
exec       = true
```

The third profile is the point: the same five keys drive a container, and
`gwarchive` learned nothing new to make that work.

### Folder config — `.access.toml`

```toml
profile = "sandboxed"
share   = ["P0097", "M0011"]
args    = ["--model", "opus"]
```

### Placeholders

One substitution pass, over a closed set, with no shell involved:

| Token | Expands to |
| --- | --- |
| `{folder}` | absolute path of the target folder |
| `{name}` | folder name, e.g. `P0104 Reddit Link Rot` |
| `{id}` | prefix, e.g. `P0104` |
| `{category}` | `Project`, `Material`, … |
| `{base}` | archive root |
| `{path}` | **only** inside `share_args` / `share_rw_args`: one shared folder |

An unknown token is an error, not an empty string — the lesson from
`agent-sandbox`, where an unset variable is fatal precisely so a silent empty
expansion cannot quietly widen or narrow a grant.

Substitution produces argv **elements**, never a string to be re-parsed. No
`shell=True`, anywhere, ever. A folder name containing a space, a quote or a
`;` is then simply a folder name — which matters here, where every folder name
contains a space.

---

## 5. Command surface

```
g agent [SELECTOR] [--profile NAME] [--with ID]... [--with-rw ID]...
        [--show] [--approve] [--dry-run] [--json] [-- AGENT ARGS...]
```

- **SELECTOR** — prefix or path, resolved by the existing `paths` helpers, the
  same way `cd`, `push` and the rest take one. Omitted means the current
  directory, which must be inside the archive.
- `--profile` overrides the configured one.
- `--with` / `--with-rw` append shared folders, each resolved through the same
  selector logic, so `--with P0097` works exactly like every other selector in
  the tool.
- `--` passes everything after it to the agent untouched.
- `--show` prints the resolved plan: profile, argv, env, shares, config files
  consulted, approval state.
- `--dry-run` is `--show` plus "would launch", per the house rule that every
  mutating command takes one and that dry-run output has the same shape as
  real output.

### `--json` does not launch

`--json` owns stdout — no spinner, no prompt, no trailing receipt. An agent
launched under it would immediately write over that contract with its own
output. So `--json` resolves, prints the plan, and exits 0 without executing.
This is a deliberate asymmetry and belongs in the command's docstring, because
it is the kind of thing that reads as a bug to whoever meets it first.

### Exit codes

`0` launched, or resolved under `--show` / `--json`. `1` the agent itself
failed, or exec failed. `2` invalid input: unknown profile, unresolvable
selector, unapproved or malformed config, missing command. Standard for the
tool, and worth stating because `2` is doing a lot of work here.

### Exec, not subprocess

`os.execvp` replaces the process, so the agent owns the tty, signals, job
control and exit status with nothing in the middle. The one caveat is that
nothing can run afterwards — no receipt, no cleanup — which is consistent with
`--json` not launching, and is why the pre-flight checks below all happen
before the exec.

---

## 6. Pre-flight

In order, all before exec, each exit 2 with a specific message:

1. Selector resolves to a folder that exists.
2. **The folder is not offloaded.** `tombstone.is_offloaded` already answers
   this. Launching an agent into an emptied folder that merely looks like a
   project is a confusing way to waste a session; say "offloaded — run
   `g pull` first" instead.
3. `.access.toml`, if present, passes the structural checks in §2.3.
4. `.access.toml` is approved, unless `--approve` or `--show`.
5. The profile exists and has a `command`.
6. `command[0]` resolves on `PATH`. Catching this here gives a clear error
   instead of a bare `ENOENT` from `execvp`.
7. Every `--with` selector resolves, and each is a directory.

---

## 7. Where the code goes

The import-layer rule is enforced by `tests/test_structure.py`, so placement
is not a matter of taste.

| New | Layer | Why |
| --- | --- | --- |
| `agentconf.py` — find, parse, merge, validate; approvals | 2 | Peer of `tombstone`: reads `.access.toml`, no knowledge of commands |
| `external.run_agent` | 2 | Joins the existing seam module beside `run_rclone` / `run_git` |
| `commands/agent.py` | 5 | Registers `agent` on the Typer app |

### Two rules this must not break

**Rule 2 — patched callables are imported as modules.** `run_agent` is a seam:
no test can exec a real agent. So call it `external.run_agent(...)`, never
`from gwarchive.external import run_agent`, **and add it to the table in
`AGENTS.md`** — `test_the_patched_set_is_complete` fails if the suite patches
something the table omits. That table is the feature's own tripwire; the
failure mode it guards against is silent.

**`commands/__init__.py` import order is the `--help` order.** Adding
`agent` means choosing its position deliberately, updating the "registers all
19 commands" count in that docstring, and updating
`test_every_command_is_registered_in_help_order`. Its `I001` ignore exists so
ruff does not alphabetise the block; do not "fix" that.

### Options

New `Annotated` aliases in `options.py`, beside the existing 17, rather than
inline `typer.Option` calls: `AgentProfile`, `WithShare`, `WithShareRw`,
`Show`, `Approve`. `DryRun` and the `--json` aliases already exist and should
be reused.

---

## 8. Tests

Assert against `--json`, never rendered tables.

- resolution: user-only config; folder override; the two concatenating for
  `share`; flags beating both
- placeholders: every token; unknown token is an error; a folder name with a
  space, a quote and a `;` survives into argv as one element
- **security**: a folder config declaring `command`/`env` is rejected; an
  unapproved config is refused; an approved-then-modified config is refused
  and the message names what changed; a symlinked or world-writable config is
  refused
- pre-flight: offloaded folder; unknown profile; `command[0]` not on `PATH`;
  unresolvable `--with`
- `--json` prints a plan and does **not** exec
- `--dry-run` output has the same shape as a real launch
- the seam: `external.run_agent` is patched, and the real one is never reached

### Two project-specific traps

**The flake builds from an allowlist.** `lib.fileset.unions` in `flake.nix`
**[verified]** lists `./src ./tests ./.github/workflows ./pyproject.toml
./uv.lock ./.ruff.toml ./README.md ./LICENSE`. A test reading a new top-level
file — an example config, say — needs that path added, and a listed path that
stops existing fails evaluation outright. Keep example configs under `tests/`
and this never arises; otherwise run `nix build` before pushing, because no CI
job runs nix.

**Do not run `typos -w`.** If the config format grows wire-format keys, they
join `tool_version` and `offloaded_at` as things that must not be
"corrected"; add them to `cspell.config.yaml` instead.

---

## 9. Shell integration

`ggd` already does `cd "$(g cd $1)"`. The natural companion is one line in the
same place:

```sh
ga() { cd "$(g cd $1)" && g agent }
```

That belongs in the user's shell config, not in `shell-init`, unless `g agent`
proves itself worth a first-class function. `shell-init`'s emitted functions
must keep using `launcher()` rather than `program()` — they are executed, not
printed — and `cd`/`here` keep their bare-`print` contract regardless.

---

## 10. Build order

1. **Done** (`feat/agent-launcher`, f43fc61 + 9ea256e). `agentconf.py`:
   discovery, parsing, validation, precedence and argv assembly, with 36 unit
   tests. Nothing imports it and nothing can execute, by design. Adds
   `"agentconf": 2` to test_structure's LAYER map -- without it the guard skips
   an unlisted module in silence and the rule would not apply at all.
2. **Done** (2d0cc1b). Approvals: store, digest, state machine and unified
   diff. The `--approve` / `--show` flags are the command layer's half and
   land with step 4. Known friction, deliberate: keyed on absolute path, so
   `g mv` costs a re-approval.
3. **Done** (e245317). `external.run_agent`, listed in the AGENTS.md patched
   table and test_structure's PATCHED. Exec by default; if/else rather than a
   fall-through, because os.execvpe is NoReturn and warn_unreachable forbids a
   guard after it -- and the fall-through silently double-launched.
4. **Done** (0c929db). `commands/agent.py`: resolution, pre-flight, `--show`,
   `--approve`, `--dry-run`, `--json`. Registered after `find`. Three bugs the
   tests found: a folder's shares reached the agent unresolved, a `foreign`
   config still demanded approval, and `--show` printed no argv because
   `detail` is --verbose-only.
5. **Done** (721405e). Exec path, four lines on top of a tested base.
   Removing run_agent from PATCHED now fails the build, which it did not
   before -- the entry stopped being decorative once something patched it.
6. **Done.** One test per exclusion mechanism plus a real pull, each checked
   against the regression it catches.

**After an independent review**, four holes were closed in a follow-up commit:
a TOCTOU between the approval hash and the parse, `--approve` running before
the structural checks, the binary being re-resolved on PATH after the chdir,
and folder `args` reaching argv (now opt-in per profile). The review also
found that the suite could go green while the approval gate was broken,
because a command test reaching a launch really exec'd and replaced pytest;
`conftest.never_really_exec` now makes that an error.

The three lower-priority findings were closed afterwards (f35a2a1): wrongly
typed values are refused rather than dropped, `-- AGENT ARGS` passes through,
and a "folder" now means a numbered folder in a category.

**Nothing from the review is outstanding.** What remains is the plan's own
open questions in §11, plus two notes from the review that were judged taste
rather than defect: approvals are never pruned, and the plan report prints
immediately before the agent's own output.

Steps 1–4 are inert — nothing can launch anything until step 5, which makes
the risky part a single small commit on top of a tested base.

---

## 11. Open questions

- ~~Does the folder config travel?~~ **Settled: yes, as `.access.toml`.** See
  §3, including the two things that follow from it — approvals ship in the
  same release, and parsing fails soft on a file that merely shares the name.
- **Should `--with` accept paths outside the archive?** Selectors elsewhere in
  the tool do not. Allowing it makes `g agent` useful for `~/gwips`-style work;
  refusing it keeps the vocabulary archive-shaped. Mild preference for
  refusing, and adding it later if it bites.
- **Per-profile `cwd`?** A container profile might want the agent started
  somewhere other than the folder. Not needed yet; `{folder}` covers the cases
  in sight.
- **What happens when no config exists anywhere?** Either refuse with "no
  profile configured" (exit 2) or fall back to `$SHELL` in the folder. Refusing
  is more honest; a fallback that silently starts a shell will be mistaken for
  a broken agent launch.

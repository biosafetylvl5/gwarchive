"""Guards on the package's shape rather than its behaviour.

Each of these replaces something that was tried as a text grep first and did
not work. The failures are recorded next to the tests, because "we already
tried that" is the useful part.
"""

import ast
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import gwarchive
import gwarchive.commands  # noqa: F401  registers the commands on `app`
from gwarchive import agentconf
from gwarchive.options import app

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "gwarchive"

# The machine-readable copy of the layering table in AGENTS.md. A module may
# import from its own layer or below, never above.
LAYER = {
    "__init__": 0,
    "naming": 0,
    "clock": 0,
    "output": 1,
    "paths": 2,
    "tombstone": 2,
    "external": 2,
    "forge": 2,
    "agentconf": 2,
    "destination": 3,
    "tarball": 3,
    "gitrepo": 3,
    "sync": 4,
    "options": 4,
    "commands": 5,
    "__main__": 6,
}

# Modules that wrap non-determinism. What actually has to be imported as a
# module is not the whole seam but the callables the suite PATCHES: a
# from-import binds the real function at import time and the double then has
# nothing to reach. Everything else in these modules -- constants, and helpers
# nobody patches -- is safe to from-import, and banning it outright would mean
# ~30 dotted calls that buy nothing.
#
# test_the_patched_set_is_complete keeps this honest: it reads the suite and
# fails if anything is patched that is not listed here.
SEAMS = {"clock", "external", "forge", "tarball"}
PATCHED = {
    "clock": {"today", "now_stamp", "archive_stamp"},
    "external": {"run_rclone", "run_zstd", "run_pokeget", "run_git", "run_agent"},
    "forge": {"request"},
    "tarball": {"pick_codec", "create_archive", "_vet_member", "_FD_WALK"},
}


def _modules() -> list[tuple[str, Path]]:
    out = []
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(SRC)
        out.append(("commands" if rel.parts[0] == "commands" and len(rel.parts) > 1 else p.stem, p))
    return out


def _module_key(name: str) -> str:
    """``gwarchive.commands.move`` -> ``commands``, a bare ``external`` -> ``external``."""
    parts = name.split(".")
    if parts[0] != "gwarchive":
        return parts[0]
    return parts[1] if len(parts) > 1 else "__init__"


def _from_import_targets(node: ast.ImportFrom) -> list[str]:
    """The gwarchive modules a from-import names, in any of its three spellings.

    ``node.module`` alone is not enough. `from gwarchive import tarball` hides
    the module in the alias list, where it was recorded as ``__init__`` -- layer
    0, so the edge pointed at nothing and passed. `from .external import
    run_rclone` is a relative import: node.level is 1 and node.module is the
    bare ``external``, which the ``startswith("gwarchive")`` test skipped
    outright. `from . import external` names the module only in the alias.
    """
    if node.level:
        names = [node.module] if node.module else [alias.name for alias in node.names]
    elif node.module and node.module.startswith("gwarchive"):
        names = [node.module] if node.module != "gwarchive" else [alias.name for alias in node.names]
    else:
        return []
    return [_module_key(name) for name in names]


def _package_imports(source: str) -> list[tuple[str, bool, int]]:
    """(module, is_from_import, lineno) for every gwarchive import in source."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [
                (_module_key(a.name), False, node.lineno)
                for a in node.names
                if a.name.startswith("gwarchive")
            ]
        elif isinstance(node, ast.ImportFrom):
            found += [(name, True, node.lineno) for name in _from_import_targets(node)]
    return found


def test_the_import_graph_points_downward() -> None:
    """Prevents a cycle, by catching the edge that would create one.

    Read as TEXT, never by importing gwarchive.* -- conftest has already
    resolved the whole graph by the time this runs, so an import-based check
    would be asserting about an outcome it caused.

    A substring version of this test failed by construction: naming.py contains
    TOMBSTONE_NAME = ".gwarchive-offload.json", so `assert "gwarchive" not in
    source` was false for a module that imports nothing.
    """
    for owner, path in _modules():
        for imported, _is_from, lineno in _package_imports(path.read_text()):
            if imported not in LAYER:
                continue
            assert LAYER[imported] <= LAYER[owner], (
                f"{path.relative_to(ROOT)}:{lineno} — {owner} (layer {LAYER[owner]}) "
                f"imports up into {imported} (layer {LAYER[imported]})"
            )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from gwarchive import tarball", ["tarball"]),
        ("from gwarchive import __version__, tarball", ["__version__", "tarball"]),
        ("from gwarchive.tarball import pick_codec", ["tarball"]),
        ("from gwarchive.commands.move import mv", ["commands"]),
        ("from .external import run_rclone", ["external"]),
        ("from . import external", ["external"]),
        ("from .commands import move", ["commands"]),
        ("import gwarchive.paths", ["paths"]),
        ("import os, gwarchive.naming as naming", ["naming"]),
        ("from pathlib import Path", []),
    ],
)
def test_the_import_parser_sees_every_spelling(source: str, expected: list[str]) -> None:
    """Both guards above read this parser, so a spelling it does not understand
    is an import neither of them can see.

    `from gwarchive import tarball` was recorded as `__init__` (layer 0, so
    always legal, and `tarball` was never checked), and every relative import
    was skipped: `from .external import run_rclone` reports module `external` at
    level 1, which the old `startswith("gwarchive")` test rejected.
    """
    found = _package_imports(source)
    assert [name for name, _is_from, _lineno in found] == expected
    # The patched-name guard reads the same helper for its module names.
    assert [name for name, is_from, _lineno in found if is_from] == [
        target
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        for target in _from_import_targets(node)
    ]


def test_the_patched_functions_are_never_from_imported() -> None:
    """Prevents a monkeypatch that silently patches nothing.

    `from gwarchive.tarball import pick_codec` binds the real function into the
    importing module, so setattr(tarball, "pick_codec", ...) rebinds a name
    nobody reads. The test that relied on it then passes for the wrong reason --
    on CI, where zstd is absent, the real pick_codec returns "tar.gz" anyway, so
    every gzip_codec test would go green with its seam dead.

    The parser, not a grep: `from gwarchive.external import` and `from
    .external import` spell the same import, and only the first is a substring
    of the source text a grep would look for. The parametrized test below
    proves both reach `_from_import_targets`.
    """
    for owner, path in _modules():
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.ImportFrom):
                continue
            for mod in _from_import_targets(node):
                if mod not in PATCHED or owner == mod:
                    continue
                for alias in node.names:
                    if alias.name in PATCHED[mod]:
                        pytest.fail(
                            f"{path.relative_to(ROOT)}:{node.lineno} — from-import of "
                            f"{mod}.{alias.name}, which the suite patches. Import the "
                            f"module and call {mod}.{alias.name}() instead."
                        )


def test_the_patched_set_is_complete() -> None:
    """Prevents PATCHED going stale the moment someone adds a test double.

    This is what makes the narrower rule safe. A per-module ban would survive a
    new patch point automatically but costs ~30 dotted calls that protect
    nothing; this costs one line in PATCHED, and forgetting that line fails
    here rather than somewhere subtle later.
    """
    patched_in_suite: dict[str, set[str]] = {}
    # *.py, not test_*.py. conftest.py is where run_rclone, run_pokeget,
    # pick_codec and archive_stamp are patched -- the highest-traffic seam site
    # in the suite -- and the glob walked straight past it. A double added
    # there was unchecked by the one test AGENTS.md calls "what makes the
    # narrower rule safe".
    for path in sorted((ROOT / "tests").rglob("*.py")):
        for mod, name in re.findall(r'setattr\(\s*(\w+)\s*,\s*"(\w+)"', path.read_text()):
            if mod in SEAMS:
                patched_in_suite.setdefault(mod, set()).add(name)
    for mod, names in patched_in_suite.items():
        missing = names - PATCHED[mod]
        assert not missing, (
            f"the suite patches {mod}.{sorted(missing)} but PATCHED does not list "
            f"{'it' if len(missing) == 1 else 'them'}; add it, and check no module "
            f"from-imports that name"
        )


def test_every_command_is_registered_in_help_order() -> None:
    """Prevents a dropped registration and a silent reorder.

    Typer lists commands in registration order and registration happens at
    import, so commands/__init__.py's import order IS this list. `ruff check
    --fix` merged and alphabetised those imports once already; .ruff.toml now
    carries a per-file-ignore, and this test is what makes a regression loud.

    `app` comes through gwarchive.__main__'s path, not straight from options,
    so a missing registration there is visible here.

    The shell version of this check, `gwarchive --help | grep -c '^  [a-z]'`,
    returns 0: Typer renders the command list inside a Rich box, so every line
    starts with a vertical bar.
    """
    expected = [
        "init",
        "create",
        "mksub",
        "mv",
        "rename",
        "cp",
        "oldify",
        "list",
        "find",
        "agent",
        "approvals",
        "push",
        "offload",
        "pull",
        "restore",
        "stats",
        "verify",
        "clears",
        "cd",
        "here",
        "shell-init",
    ]
    actual = [c.name or (c.callback.__name__ if c.callback else "?") for c in app.registered_commands]
    assert actual == expected


def test_config_floors_agree() -> None:
    """Prevents ruff autofixing code into syntax the floor Python cannot parse.

    .ruff.toml is standalone on purpose, so ruff cannot infer target-version
    from requires-python. That makes this the only thing keeping the four
    declarations in step.
    """
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    requires = pyproject["project"]["requires-python"]
    floor_match = re.search(r"(\d+)\.(\d+)", requires)
    assert floor_match, f"cannot read a floor out of requires-python = {requires!r}"
    floor = floor_match.groups()

    mypy_version = pyproject["tool"]["mypy"]["python_version"]
    assert tuple(mypy_version.split(".")) == floor, "[tool.mypy].python_version"

    ruff_target = re.search(r'target-version = "py(\d)(\d+)"', (ROOT / ".ruff.toml").read_text())
    assert ruff_target, ".ruff.toml has no target-version"
    assert ruff_target.groups() == floor, ".ruff.toml target-version"

    workflow = (ROOT / ".github" / "workflows" / "tests.yaml").read_text()
    legs = re.findall(r"['\"](\d+\.\d+(?:\.\d+)?)['\"]", workflow)
    assert legs, "no python-version matrix found in tests.yaml"
    lowest = min(tuple(int(x) for x in leg.split(".")) for leg in legs)
    assert lowest[:2] == tuple(int(x) for x in floor), "tests.yaml matrix floor"


def test_every_cited_agents_md_section_exists() -> None:
    """Keeps a docstring from sending you to a heading that was renamed away.

    These pointers rot silently and in one direction: AGENTS.md gets
    reorganised, a section is renamed or folded into a neighbour, and the
    docstring still reads as authoritative while naming something that has not
    existed for months. That is worse than no pointer, because it costs a
    search of the whole file before you conclude it is gone. Nine of the ten
    citations in the tree had rotted by the time this was written, across four
    modules; only destination.py's was still live.

    A grep for the section names was tried first and cannot do this: it finds
    the citations but cannot tell a live heading from a deleted one, which is
    the only question being asked.

    Matched against the whole file rather than line by line, because the line
    is 110 characters and two of those nine wrapped between ``AGENTS.md,`` and
    the quoted name. A per-line regex silently found eight of ten -- it missed
    exactly the two the reflow had split, which is the failure this test is
    for.

    Headings are taken from outside fenced blocks. No block starts a line with
    ``#`` today, but most of this file is shell, and one that did would invent
    a heading and make this pass for a section nobody ever wrote.
    """
    headings: set[str] = set()
    fenced = False
    for line in (ROOT / "AGENTS.md").read_text().splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            headings.add(line.lstrip("#").strip())
    assert headings, "no headings found in AGENTS.md"

    cited = re.compile(r'AGENTS\.md,\s*"([^"]+)"')
    rotted: list[str] = []
    for path in sorted([*SRC.rglob("*.py"), *(ROOT / "tests").rglob("*.py")]):
        text = path.read_text()
        for match in cited.finditer(text):
            if match.group(1) not in headings:
                line_number = text.count("\n", 0, match.start()) + 1
                rotted.append(f"{path.relative_to(ROOT)}:{line_number} cites {match.group(1)!r}")
    assert not rotted, "AGENTS.md sections cited but not present:\n  " + "\n  ".join(rotted)


def test_version_matches_package_metadata() -> None:
    """Prevents a half-finished `cz bump` from going unnoticed.

    This covers two of the version's three copies -- [project].version and
    __init__.__version__ -- which exist because commitizen needs a static literal
    and importlib.metadata raises PackageNotFoundError inside the zipapp. cz bump
    writes them; nothing else checks they agree. The --version test cannot: it
    compares the output to the same source of truth it came from.

    It matters beyond cosmetics -- __version__ is stamped into every tombstone
    written to a remote as "tool_version".
    """
    importlib_metadata = pytest.importorskip("importlib.metadata")
    try:
        installed = importlib_metadata.version("gwarchive")
    except importlib_metadata.PackageNotFoundError:
        pytest.skip("gwarchive is not installed as a distribution")
    assert installed == gwarchive.__version__

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == gwarchive.__version__


def test_the_lock_records_the_current_version() -> None:
    """Prevents a hand bump that only CI's `uv sync --locked` would notice.

    Locally `uv sync` relocks silently, so a stale lock surfaces only in CI.
    Separate from the test above so a missing distribution cannot skip it.
    """
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    (entry,) = [p for p in lock["package"] if p["name"] == "gwarchive"]
    assert entry["version"] == gwarchive.__version__, "run `uv lock`, or bump with `cz bump`"


def test_setup_uv_is_pinned_to_a_tag_that_exists() -> None:
    """Prevents a workflow that dies in "Set up job" before running anything.

    setup-uv publishes no floating major tags from v8 on; only a full `vX.Y.Z`
    tag or a commit SHA resolves.
    """
    for workflow in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        for ref in re.findall(r"astral-sh/setup-uv@(\S+)", workflow.read_text()):
            major = re.fullmatch(r"v(\d+)", ref)
            assert not (major and int(major.group(1)) >= 8), f"{workflow.name}: setup-uv@{ref}"


def test_the_emitted_launcher_actually_runs(tmp_path: Path) -> None:
    """Prevents shell-init emitting something that parses but cannot execute.

    Every other shell-init test greps the emitted text. None runs it -- which is
    how Path(__file__) survived into a package, where it named a submodule that
    exists and is not runnable. This is also the only check on the cd contract
    outside CliRunner: a real process, real stdout, nothing but the path.
    """
    from gwarchive.commands.shell import launcher

    env = {"GWARCHIVE_BASE": str(tmp_path), "PATH": "/usr/bin:/bin"}
    base = [*launcher()]
    subprocess.run([*base, "init"], check=True, capture_output=True, env=env)
    subprocess.run([*base, "create", "P", "Alpha"], check=True, capture_output=True, env=env)

    proc = subprocess.run([*base, "cd", "P1"], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(tmp_path / "Project" / "P0001 Alpha")
    assert proc.stderr == ""


def test_the_version_guard_parses_on_old_python() -> None:
    """Prevents the guard failing before it can report why.

    __main__.py must parse under the interpreters it exists to turn away. If it
    used syntax newer than its own floor, a 3.9 user would get a SyntaxError
    instead of the sentence explaining the problem.
    """
    source = (SRC / "__main__.py").read_text()
    head = source[: source.index("from gwarchive")]
    compile(head, "__main__.py", "exec")
    assert "sys.version_info" in head
    assert sys.version_info >= (3, 11)


def test_isolate_leaves_no_gwarchive_setting_but_the_base() -> None:
    """Prevents a developer's shell from deciding what the suite exercises.

    The fixture once cleared three names from a list, while AGENTS.md said it
    cleared by prefix; a GWARCHIVE_REMOTE or a git-server setting in the
    developer's environment then reached every test. Run the suite with one
    exported to see this fail against a list-based fixture.
    """
    leaked = sorted(n for n in os.environ if n.startswith("GWARCHIVE_") and n != "GWARCHIVE_BASE")
    assert leaked == []


def test_isolate_redirects_the_agent_config_and_approval_store(tmp_path: Path) -> None:
    """The archive was never the only thing a test could reach.

    `agents.toml` and the approval store resolve under $XDG_CONFIG_HOME and
    $XDG_STATE_HOME, and `isolate` set neither. A test that forgot the
    `user_config` fixture read the developer's real profiles and wrote their
    real approvals -- passing locally, behaving differently in CI, where
    neither file exists.
    """
    assert not agentconf.user_config_path().is_relative_to(Path.home() / ".config")
    assert not agentconf.approvals_path().is_relative_to(Path.home() / ".local")
    for path in (agentconf.user_config_path(), agentconf.approvals_path()):
        assert path.is_relative_to(tmp_path.parent.parent), path


def test_isolate_pins_the_umask() -> None:
    """`read_access` refuses a group-writable .access.toml, and the helpers
    that write one use the ambient umask. Under `umask 002` that was 39
    failures: the environment, not the code, deciding whether the assertion
    held."""
    current = os.umask(0o022)
    os.umask(current)
    assert current == 0o022

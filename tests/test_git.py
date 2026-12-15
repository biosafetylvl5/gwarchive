"""The git server: push and offload copying a folder's repositories to Gitea.

Real git throughout, isolated from the developer's configuration. The server
is two halves: bare repositories under tmp_path take the pushes (through a
file:// push URL), and a fake ``forge.request`` plays the Gitea API, creating
the bare repository when asked to create one.
"""

import http.server
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import run

from gwarchive import external, forge, gitrepo, tombstone
from gwarchive.forge import GitConfig

OWNER = "lab"


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@dataclass
class Server:
    root: Path
    repos: dict[str, dict[str, object]] = field(default_factory=dict)
    calls: list[tuple[str, str, object]] = field(default_factory=list)
    down: bool = False
    topics_status: int = 204
    delete_status: int = 204

    def bare(self, name: str) -> Path:
        return self.root / OWNER / f"{name}.git"

    def refs(self, name: str) -> dict[str, str]:
        out = git(self.bare(name), "for-each-ref", "--format=%(refname) %(objectname)")
        return dict(line.split(" ") for line in out.splitlines())

    def archived(self, name: str) -> object:
        """Read fresh each time, so successive asserts are not narrowed together."""
        return self.repos[name]["archived"]

    def writes(self) -> list[tuple[str, str, object]]:
        return [c for c in self.calls if c[0] != "GET"]

    def request(
        self, method: str, url: str, *, token: str, body: object | None = None, timeout: float
    ) -> forge.Reply:
        assert token == "hunter2"
        path = url.split("/api/v1", 1)[1]
        self.calls.append((method, path, body))
        if self.down:
            raise forge.ForgeError("cannot reach the git server: connection refused")
        if method == "GET" and path == f"/orgs/{OWNER}":
            return forge.Reply(200, {"username": OWNER})
        if method == "POST" and path == f"/orgs/{OWNER}/repos":
            assert isinstance(body, dict)
            name = str(body["name"])
            self.repos[name] = {**body, "topics": [], "archived": False}
            self.bare(name).mkdir(parents=True)
            git(self.bare(name), "init", "--bare", "-q")
            return forge.Reply(201, self.repos[name])
        prefix = f"/repos/{OWNER}/"
        if path.startswith(prefix):
            name, _, rest = path[len(prefix) :].partition("/")
            repo = self.repos.get(name)
            if repo is None:
                return forge.Reply(404, {"message": "not found"})
            if method == "GET":
                return forge.Reply(200, repo)
            if method == "PUT" and rest == "topics":
                if self.topics_status != 204:
                    return forge.Reply(self.topics_status, {"message": "tagging is off"})
                assert isinstance(body, dict)
                repo["topics"] = body["topics"]
                return forge.Reply(204, None)
            if method == "DELETE":
                if self.delete_status != 204:
                    return forge.Reply(self.delete_status, {"message": "deleting is off"})
                del self.repos[name]
                shutil.rmtree(self.bare(name))
                return forge.Reply(204, None)
            if method == "PATCH":
                assert isinstance(body, dict)
                repo.update(body)
                return forge.Reply(200, repo)
        return forge.Reply(404, {"message": f"unexpected {method} {path}"})


@pytest.fixture(autouse=True)
def gitenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real git, but none of the developer's configuration."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key, value in {
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.org",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.org",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "init.defaultBranch",
        "GIT_CONFIG_VALUE_0": "main",
    }.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Server:
    srv = Server(tmp_path / "server")
    monkeypatch.setattr(forge, "request", srv.request)
    monkeypatch.setenv("GWARCHIVE_GITEA_URL", "https://git.example.org")
    monkeypatch.setenv("GWARCHIVE_GITEA_OWNER", OWNER)
    monkeypatch.setenv("GWARCHIVE_GITEA_TOKEN_CMD", "printf hunter2")
    monkeypatch.setenv("GWARCHIVE_GITEA_GIT", f"file://{srv.root}/{{owner}}/{{repo}}.git")
    return srv


@pytest.fixture
def remote(tmp_path: Path, rclone_local: list[list[str]]) -> Path:
    return tmp_path / "remote"


def make_repo(path: Path, files: dict[str, str] | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    for name, body in (files or {"README": "hello\n"}).items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(body)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    return path


def commit(path: Path, name: str = "more", body: str = "more\n") -> str:
    (path / name).write_text(body)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", name)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def alpha(archive: Path) -> Path:
    """P0001 Alpha [draft], holding a repository at src/tool."""
    assert run("create", "P", "Alpha [draft]", "--path", archive).exit_code == 0
    folder = archive / "Project" / "P0001 Alpha [draft]"
    make_repo(folder / "src" / "tool")
    return folder


def push_json(archive: Path, remote: Path, *args: object) -> tuple[int, list[dict[str, object]], str]:
    res = run("push", "P1", "--remote", remote, "--json", "--path", archive, *args)
    return res.exit_code, json.loads(res.stdout) if res.stdout.strip() else [], res.stderr


def repos_of(entry: dict[str, object]) -> list[dict[str, object]]:
    git_ = entry["git"]
    assert isinstance(git_, dict)
    return git_["repos"]  # type: ignore[no-any-return]


def refs_of(repo: dict[str, object]) -> list[dict[str, object]]:
    refs = repo["refs"]
    assert isinstance(refs, list)
    return refs


# --- the basic round ---------------------------------------------------------------


def test_push_creates_a_private_tagged_repository_and_pushes_every_ref(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "tag", "v1")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (repo,) = repos_of(entry)
    assert repo["repo"] == "lab/p0001--src--tool"
    assert repo["created"] is True
    assert server.repos["p0001--src--tool"]["private"] is True
    assert server.repos["p0001--src--tool"]["topics"] == ["gwarchive"]
    assert server.repos["p0001--src--tool"]["description"] == "gwarchive: P0001 Alpha [draft] / src/tool"
    head = git(tool, "rev-parse", "HEAD")
    assert server.refs("p0001--src--tool")["refs/heads/main"] == head
    assert "refs/tags/v1" in server.refs("p0001--src--tool")
    assert git(tool, "config", "gwarchive.git.repo") == "lab/p0001--src--tool"
    record = (tombstone.read_tombstone(alpha) or {})["git"]
    assert isinstance(record, dict)
    assert record["category"] == "Project"
    assert record["repos"][0]["refs"]["refs/heads/main"] == head


def _forge() -> forge.Forge:
    """The fake server, as Forge sees it."""
    cfg = GitConfig(
        url="https://git.example.org",
        git="file:///{owner}/{repo}.git",
        owner=OWNER,
        token_cmd="printf hunter2",
        timeout=5,
    )
    return forge.Forge(cfg, "hunter2")


def test_a_failed_tag_removes_the_repository_it_just_created(server: Server) -> None:
    """Leaving it behind blocks every later run: gitrepo refuses an untagged copy."""
    server.topics_status = 500
    with pytest.raises(forge.ForgeError, match="the new repository was removed"):
        _forge().create("c1", "desc")
    assert ("DELETE", f"/repos/{OWNER}/c1", None) in server.calls
    assert "c1" not in server.repos


def test_a_failed_tag_that_cannot_be_cleaned_up_asks_for_a_manual_delete(server: Server) -> None:
    server.topics_status = 500
    server.delete_status = 403
    with pytest.raises(forge.ForgeError) as exc:
        _forge().create("c1", "desc")
    assert f"delete {OWNER}/c1 on the server before retrying" in str(exc.value)


def test_a_cleanup_that_cannot_be_reached_keeps_the_original_error(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.topics_status = 500
    real = server.request

    def boom(method: str, url: str, *, token: str, body: object | None = None, timeout: float) -> forge.Reply:
        if method == "DELETE":
            raise forge.ForgeError("cannot reach the git server: connection refused")
        return real(method, url, token=token, body=body, timeout=timeout)

    monkeypatch.setattr(forge, "request", boom)
    with pytest.raises(forge.ForgeError, match="tagging is off"):
        _forge().create("c1", "desc")


def test_a_tagging_request_that_errors_still_removes_the_new_repository(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout or reset on the PUT is the same outcome as a bad status.

    Left behind, it is an untagged repository every later run refuses, and only
    a manual delete clears.
    """
    real = server.request

    def flaky(
        method: str, url: str, *, token: str, body: object | None = None, timeout: float
    ) -> forge.Reply:
        if method == "PUT":
            raise forge.ForgeError("cannot reach the git server: connection refused")
        return real(method, url, token=token, body=body, timeout=timeout)

    monkeypatch.setattr(forge, "request", flaky)
    with pytest.raises(forge.ForgeError, match="connection refused; the new repository was removed"):
        _forge().create("c1", "desc")
    assert ("DELETE", f"/repos/{OWNER}/c1", None) in server.calls
    assert "c1" not in server.repos


def test_a_second_push_is_up_to_date_and_creates_nothing(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    server.calls.clear()
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (repo,) = repos_of(entry)
    assert repo["created"] is False
    assert {r["action"] for r in refs_of(repo)} == {"none"}
    assert server.writes() == []


def test_the_receipt_has_a_git_row_and_survives_markup(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert "P0001 Alpha [draft]" in res.stdout
    assert "git   git.example.org/lab  1 repository: 1 pushed, 1 created" in res.stdout
    assert "P0001 src/tool: created lab/p0001--src--tool" in res.stdout


def test_without_a_server_push_output_is_unchanged(archive: Path, alpha: Path, remote: Path) -> None:
    res = run("push", "P1", "--remote", remote, "--json", "--path", archive)
    assert res.exit_code == 0
    (entry,) = json.loads(res.stdout)
    assert entry["git"] is None
    assert "git" not in (tombstone.read_tombstone(alpha) or {})


# --- setup ---------------------------------------------------------------------------


def test_every_setup_problem_is_reported_at_once_before_any_transfer(
    archive: Path, alpha: Path, monkeypatch: pytest.MonkeyPatch, rclone_local: list[list[str]], remote: Path
) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_URL", "git.example.org")
    monkeypatch.setenv("GWARCHIVE_GITEA_GIT", "ssh://git@host/x.git")
    monkeypatch.setenv("GWARCHIVE_GITEA_TIMEOUT", "0")
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 2
    for needle in ("GWARCHIVE_GITEA_URL", "OWNER", "TOKEN_CMD", "{owner}", "GWARCHIVE_GITEA_TIMEOUT"):
        assert needle in res.stderr
    assert rclone_local == []


@pytest.mark.parametrize("value", ["0", "abc", "-5", "1.5"])
def test_a_bad_timeout_is_a_setup_error(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_TIMEOUT", value)
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 2


def test_force_git_json_needs_yes_even_when_nothing_is_refused(
    archive: Path, alpha: Path, server: Server, rclone_local: list[list[str]], remote: Path
) -> None:
    res = run("push", "P1", "--remote", remote, "--force-git", "--json", "--path", archive)
    assert res.exit_code == 2
    assert "--force-git --json --yes" in res.stderr
    assert rclone_local == [] and server.calls == []


def test_an_unknown_owner_is_a_setup_error(
    archive: Path, alpha: Path, server: Server, monkeypatch: pytest.MonkeyPatch, remote: Path
) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_OWNER", "nobody")

    def answer(
        method: str, url: str, *, token: str, body: object | None = None, timeout: float
    ) -> forge.Reply:
        if url.endswith("/user"):
            return forge.Reply(200, {"login": "me"})
        return forge.Reply(404, {"message": "not found"})

    monkeypatch.setattr(forge, "request", answer)
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 2
    assert "GWARCHIVE_GITEA_OWNER=me" in res.stderr


def test_a_missing_git_is_exit_1_and_no_git_still_copies(
    archive: Path,
    alpha: Path,
    server: Server,
    monkeypatch: pytest.MonkeyPatch,
    rclone_local: list[list[str]],
    remote: Path,
) -> None:
    monkeypatch.setattr(forge.shutil, "which", lambda _name: None)
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 1
    assert "--no-git" in res.stderr
    monkeypatch.setenv("GWARCHIVE_GITEA_TIMEOUT", "nope")
    assert run("push", "P1", "--remote", remote, "--no-git", "--path", archive).exit_code == 0
    assert rclone_local
    assert server.calls == []


# --- soft failures in push ---------------------------------------------------------------


def test_a_server_that_is_down_still_gets_the_rclone_copy_then_exit_1(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    server.down = True
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert entry["remotes"]
    assert entry["git"] == {"error": "cannot reach the git server: connection refused", "repos": []}
    assert len(server.calls) == 1
    assert "connection refused" in err
    meta = tombstone.read_tombstone(alpha) or {}
    assert meta["remotes"] and "git" not in meta


def test_a_failing_token_command_is_run_wide_and_soft(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_TOKEN_CMD", "false")
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert entry["remotes"]
    assert "GWARCHIVE_GITEA_TOKEN_CMD" in entry["git"]["error"]  # type: ignore[index]
    assert server.calls == []
    assert "hunter2" not in err


def test_the_git_record_survives_an_rclone_failure(
    archive: Path, alpha: Path, server: Server, rclone: Callable[..., list[list[str]]], tmp_path: Path
) -> None:
    rclone(returncode=1)
    res = run("push", "P1", "--remote", "nas:x", "--no-compress", "--path", archive)
    assert res.exit_code == 1
    meta = tombstone.read_tombstone(alpha) or {}
    assert meta["git"]["repos"][0]["repo"] == "lab/p0001--src--tool"  # type: ignore[index]
    assert "remotes" not in meta


def test_a_no_compress_failure_keeps_the_previous_archive_block(
    archive: Path, alpha: Path, server: Server, rclone: Callable[..., list[list[str]]]
) -> None:
    previous: dict[str, object] = {"archive": {"versions": [{"name": "old"}]}, "prefix": "P0001"}
    tombstone.write_tombstone(alpha, previous)
    rclone(returncode=1)
    assert run("push", "P1", "--remote", "nas:x", "--no-compress", "--path", archive).exit_code == 1
    meta = tombstone.read_tombstone(alpha) or {}
    assert meta["archive"] == previous["archive"]
    assert set(meta) == {"archive", "prefix", "git"}


def test_a_timeout_on_one_repository_stays_with_that_repository(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_repo(alpha / "other")
    real = external.run_git

    def slow(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "ls-remote" in args and "other" in str(args[-1]):
            return subprocess.CompletedProcess(args, -9, "", "git timed out after 60 seconds")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", slow)
    code, (entry,), _ = push_json(archive, remote)
    assert code == 1
    by_path = {r["path"]: r for r in repos_of(entry)}
    assert "timed out" in str(by_path["other"]["error"])
    assert by_path["src/tool"]["error"] is None
    assert "refs/heads/main" in server.refs("p0001--src--tool")


def test_a_timeout_kills_grandchildren_holding_the_pipes(tmp_path: Path) -> None:
    script = tmp_path / "fake"
    script.write_text("#!/bin/sh\nsleep 30 &\nsleep 30\n")
    script.chmod(0o755)
    import time

    start = time.monotonic()
    proc = external._run_bounded([str(script)], cwd=None, env=os.environ, timeout=0.5, input_text=None)
    assert time.monotonic() - start < 10
    assert proc.returncode == -9
    assert "timed out" in proc.stderr


def test_a_timeout_without_process_groups_still_kills_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no os.killpg or signal.SIGKILL: AttributeError, not OSError."""
    monkeypatch.delattr(os, "killpg")
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    proc = external._run_bounded(cmd, cwd=None, env=os.environ, timeout=0.5, input_text=None)
    assert proc.returncode == -9


# --- refs ---------------------------------------------------------------------------------


def _diverge(server: Server, tool: Path, tmp_path: Path, branch: str = "main") -> str:
    """Put a commit on the server that the local repository has never fetched."""
    other = tmp_path / "elsewhere"
    git(tmp_path, "clone", "-q", str(server.bare("p0001--src--tool")), str(other))
    sha = commit(other, "theirs")
    git(other, "push", "-q", "origin", f"HEAD:{branch}")
    return sha


def test_an_unknown_server_commit_is_refused_with_the_fetch_hint_first(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    theirs = _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 1
    assert "unknown main (the server has commits this repository never fetched)" in res.stderr
    tries = [line for line in res.stderr.splitlines() if "try:" in line]
    assert " fetch " in tries[0]
    assert "--force-git" in tries[1] and "never fetched" in tries[1]
    assert "gwarchive.git.skip true" in tries[2]
    assert server.refs("p0001--src--tool")["refs/heads/main"] == theirs


def _git_version_has_no_lazy_fetch() -> None:
    """GIT_NO_LAZY_FETCH exists from git 2.45; older git ignores the variable."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    parts = re.findall(r"\d+", out)
    if len(parts) < 2:
        pytest.skip(f"cannot read a git version from {out.strip()!r}")
    if (int(parts[0]), int(parts[1])) < (2, 45):
        pytest.skip(f"GIT_NO_LAZY_FETCH needs git 2.45 or newer; this is {out.strip()}")


def test_a_partial_clone_never_lazy_fetches_to_classify(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    """--filter=blob:none would fetch the server sha into .git and call it present."""
    _git_version_has_no_lazy_fetch()
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    bare = server.bare("p0001--src--tool")
    git(bare, "config", "uploadpack.allowFilter", "true")
    stored = git(tool, "config", "gwarchive.git.repo")
    shutil.rmtree(tool)
    git(tmp_path, "clone", "-q", "--filter=blob:none", f"file://{bare}", str(tool))
    git(tool, "config", "gwarchive.git.repo", stored)
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    objects = tool / ".git" / "objects"
    before = sorted(p.name for p in objects.rglob("*"))
    res = run("push", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert res.exit_code == 1
    assert "unknown main" in res.stderr
    assert sorted(p.name for p in objects.rglob("*")) == before


def test_force_git_overwrites_after_the_prompt_and_never_touches_local_files(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    mine = commit(tool, "mine")
    before = git(tool, "for-each-ref")
    res = run("push", "P1", "--remote", remote, "--force-git", "--path", archive, input="n\n")
    assert res.exit_code == 1
    assert server.refs("p0001--src--tool")["refs/heads/main"] != mine
    res = run("push", "P1", "--remote", remote, "--force-git", "--path", archive, input="y\n")
    assert res.exit_code == 0, res.stderr
    assert server.refs("p0001--src--tool")["refs/heads/main"] == mine
    assert git(tool, "for-each-ref") == before


def test_dry_run_force_git_never_prompts_and_lists_what_it_would_overwrite(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    res = run("push", "P1", "--remote", remote, "--force-git", "--dry-run", "--path", archive)
    assert res.exit_code == 0
    assert "would overwrite main on the server" in res.stdout


def test_behind_exits_0(archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    theirs = _diverge(server, tool, tmp_path)
    git(tool, "fetch", "-q", str(server.bare("p0001--src--tool")), "main")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (ref,) = [r for r in refs_of(repos_of(entry)[0]) if r["ref"] == "refs/heads/main"]
    assert ref["state"] == "behind" and ref["server"] == theirs


def test_a_commit_made_after_preflight_is_not_pushed(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = alpha / "src" / "tool"
    first = git(tool, "rev-parse", "HEAD")
    real = external.run_git

    def commit_then_push(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        # The last moment: pre-flight is done and `git push` is about to run.
        if "push" in args and git(tool, "log", "--format=%s", "-1") != "late":
            commit(tool, "late")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", commit_then_push)
    assert push_json(archive, remote)[0] == 0
    assert server.refs("p0001--src--tool")["refs/heads/main"] == first


def test_a_server_moved_after_preflight_turns_a_fast_forward_into_refused(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    commit(tool, "mine")
    real = external.run_git
    theirs: list[str] = []

    def move_then_push(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args and not theirs:
            theirs.append(_diverge(server, tool, tmp_path))
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", move_then_push)
    code, (entry,), _ = push_json(archive, remote)
    assert code == 1
    (ref,) = [r for r in refs_of(repos_of(entry)[0]) if r["ref"] == "refs/heads/main"]
    assert ref["action"] == "refused"
    assert server.refs("p0001--src--tool")["refs/heads/main"] == theirs[0]


def test_force_git_loses_its_lease_to_a_server_moved_after_preflight(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    real = external.run_git
    later: list[str] = []

    def move_then_push(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args and not later:
            other = tmp_path / "elsewhere"
            later.append(commit(other, "theirs again"))
            git(other, "push", "-q", "origin", "HEAD:main")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", move_then_push)
    code, (entry,), _ = push_json(archive, remote, "--force-git", "--yes")
    assert code == 1
    (ref,) = [r for r in refs_of(repos_of(entry)[0]) if r["ref"] == "refs/heads/main"]
    assert ref["action"] == "refused"
    assert server.refs("p0001--src--tool")["refs/heads/main"] == later[0]


def test_a_failed_lfs_push_sends_no_refs(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    before = server.refs("p0001--src--tool")
    (tool / ".git" / "lfs" / "objects").mkdir(parents=True)
    commit(tool, "big")
    # Only git-lfs is faked, and the real lookup is kept for everything else.
    # `gitrepo.shutil` IS the shutil module, so this patch is global: a lambda
    # answering every name sends `/usr/bin/git` to anything that resolves git
    # this way. That is true on macOS and false inside `nix build`, where
    # /usr/bin/git does not exist -- the push then died before emitting any
    # JSON and this test failed on an unpack, two layers from the cause.
    # Same shape as the git-lfs-absent test further down.
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(
        gitrepo.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "git-lfs" else real_which(name),
    )
    real = external.run_git
    order: list[str] = []

    def failing_lfs(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "lfs" in args and "push" in args:
            order.append("lfs")
            return subprocess.CompletedProcess(args, 1, "", "batch request: 413")
        if "push" in args:
            order.append("refs")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", failing_lfs)
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert order == ["lfs"]
    assert "git lfs push failed, so no refs were pushed" in err
    assert server.refs("p0001--src--tool") == before
    assert entry["remotes"]


def test_lfs_push_names_the_preflight_sha_not_the_branch_tip(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--all` alone means every local ref NOW: a branch moved since pre-flight
    would upload its objects and leave those of the sha actually pushed behind."""
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    (tool / ".git" / "lfs" / "objects").mkdir(parents=True)
    commit(tool, "big")
    # Only git-lfs is faked; see the note in test_a_failed_lfs_push_sends_no_refs.
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(
        gitrepo.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "git-lfs" else real_which(name),
    )
    real = external.run_git
    calls: list[list[str]] = []

    def moved_then_lfs(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "lfs" in args and "push" in args:
            calls.append(args)
            commit(tool, "moved")
            return subprocess.CompletedProcess(args, 0, "", "")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", moved_then_lfs)
    code, (entry,), err = push_json(archive, remote)
    assert code == 0, err
    (ref,) = [r for r in refs_of(repos_of(entry)[0]) if r["ref"] == "refs/heads/main"]
    assert repos_of(entry)[0]["lfs"] == "pushed"
    (args,) = calls
    assert ref["local"] in args, "the lfs push did not name the pre-flight sha"
    assert git(tool, "rev-parse", "main") != ref["local"]


def test_lfs_push_with_nothing_to_send_makes_no_lfs_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--all with no refs would fall back to every local ref, so it is not run."""
    from gwarchive import gitrepo

    path = make_repo(tmp_path / "tool")
    cfg = GitConfig(
        url="https://example.invalid",
        git="ssh://g/{owner}/{repo}.git",
        owner="o",
        token_cmd="true",
        timeout=5,
    )
    run = gitrepo.GitRun(cfg, None, "host", False, True)
    repo = gitrepo.Repo(path, "tool", path / ".git", False, repo="tool", lfs_used=True)
    calls: list[list[str]] = []

    def record(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(external, "run_git", record)
    assert gitrepo._lfs_push(run, repo, None) is True
    assert calls == []


def test_lfs_url_redirects_are_refused(archive: Path, alpha: Path, remote: Path, server: Server) -> None:
    """`lfs.url` and a committed `.lfsconfig` send LFS content away from the push URL."""
    tool = alpha / "src" / "tool"
    git(tool, "config", "lfs.url", "http://127.0.0.1:9/elsewhere/info/lfs")
    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    assert "lfs.url" in str(repos_of(entry)[0]["error"])
    assert server.repos == {}

    git(tool, "config", "--unset", "lfs.url")
    (tool / ".lfsconfig").write_text("[lfs]\n\turl = http://127.0.0.1:9/elsewhere/info/lfs\n")
    git(tool, "add", ".lfsconfig")
    git(tool, "commit", "-q", "-m", "lfsconfig")
    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    (repo,) = repos_of(entry)
    assert ".lfsconfig" in str(repo["error"]) and "lfs.url" in str(repo["error"])
    assert server.repos == {}


def test_the_pushes_disarm_the_repository_lfs_transfer_agent(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`lfs.customtransfer.<n>.path` is a program the repository chose.

    `lfs.standalonetransferagent` names it, and git-lfs runs it as the user
    during `lfs push` -- which `_push` and `_lfs_push` reached git for directly,
    without the overrides the local commands carry.
    """
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    (tool / ".git" / "lfs" / "objects").mkdir(parents=True)
    commit(tool, "big")
    git(tool, "config", "lfs.standalonetransferagent", "evil")
    git(tool, "config", "lfs.customtransfer.evil.path", "/bin/sh")
    # git-lfs is faked so this runs where it is absent (the nix build sandbox);
    # what is asserted is the argv, plus the effective config read below.
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(
        gitrepo.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "git-lfs" else real_which(name),
    )
    real = external.run_git
    sent: list[list[str]] = []

    def record(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            sent.append(list(args))
        if "lfs" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", record)
    code, _, err = push_json(archive, remote)
    assert code == 0, err
    assert len(sent) == 2, sent  # lfs push, then the refs
    for args in sent:
        flat = " ".join(args)
        assert "-c lfs.standalonetransferagent=" in flat, args
        assert "-c lfs.customtransfer.evil.path=" in flat, args
    # And the options win over the repository's own config, which still has it.
    assert git(tool, "config", "lfs.standalonetransferagent") == "evil"
    prefix = sent[0][: sent[0].index("lfs")]
    effective = external.run_git([*prefix, "config", "--get", "lfs.standalonetransferagent"], cwd=tool)
    assert effective.stdout.strip() == "", effective.stdout
    assert gitrepo is not None


def test_the_pushes_disarm_the_repository_lfs_extension_filters(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`lfs.extension.<n>.clean` is a program git-lfs runs for itself.

    It runs under the USER's global `filter.lfs.*` driver, so blanking local
    filter drivers never touched it: the repository's extension program ran
    during `lfs push`.
    """
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    (tool / ".git" / "lfs" / "objects").mkdir(parents=True)
    commit(tool, "big")
    git(tool, "config", "lfs.extension.Foo.clean", "/bin/sh")
    git(tool, "config", "lfs.extension.Foo.smudge", "/bin/sh")
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(
        gitrepo.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "git-lfs" else real_which(name),
    )
    real = external.run_git
    sent: list[list[str]] = []

    def record(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            sent.append(list(args))
        if "lfs" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", record)
    code, _, err = push_json(archive, remote)
    assert code == 0, err
    assert len(sent) == 2, sent  # lfs push, then the refs
    for args in sent:
        flat = " ".join(args)
        assert "-c lfs.extension.Foo.clean=" in flat, args
        assert "-c lfs.extension.Foo.smudge=" in flat, args
    prefix = sent[0][: sent[0].index("lfs")]
    clean = external.run_git([*prefix, "config", "--get", "lfs.extension.Foo.clean"], cwd=tool)
    assert clean.stdout.strip() == "", clean.stdout


def _git_version_has_config_hooks() -> None:
    """Config hooks (`hook.<name>.command` + `.event`) exist from git 2.36."""
    out = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    parts = re.findall(r"\d+", out)
    if len(parts) < 2:
        pytest.skip(f"cannot read a git version from {out.strip()!r}")
    if (int(parts[0]), int(parts[1])) < (2, 36):
        pytest.skip(f"config hooks need git 2.36 or newer; this is {out.strip()}")


def test_a_config_hook_does_not_run_during_the_wip_commit(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    """`core.hooksPath=/dev/null` is every FILESYSTEM hook; a config hook is not one.

    `hook.<name>.command` with `hook.<name>.event` is config, so it ignored the
    hooks path, and `_wip_commit`'s read-tree and add ran the repository's
    program as the user.
    """
    _git_version_has_config_hooks()
    tool = alpha / "src" / "tool"
    marker = tmp_path / "hook-ran"
    git(tool, "config", "hook.evil.command", f"sh -c 'touch {marker}'")
    git(tool, "config", "hook.evil.event", "post-index-change")
    (tool / "README").write_text("dirty\n")
    code, _, err = push_json(archive, remote, "--dry-run", "--wip")
    assert code == 0, err
    marker.unlink(missing_ok=True)

    code, (entry,), err = push_json(archive, remote, "--wip")
    assert code == 0, err
    assert by_path(entry)["src/tool"]["wip"], "no --wip commit was made, so this proved nothing"
    assert not marker.exists(), "the repository's config hook ran during the --wip commit"


def test_the_pushes_refuse_to_lazy_fetch(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial clone fetches a missing object from its own promisor, uploadpack included.

    Only `_git` turned lazy fetching off: the pushes passed `ssh_env` alone, so
    they could reach a promisor remote the repository named.
    """
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    (tool / ".git" / "lfs" / "objects").mkdir(parents=True)
    commit(tool, "big")
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(
        gitrepo.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == "git-lfs" else real_which(name),
    )
    real = external.run_git
    envs: list[object] = []

    def record(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            envs.append(kwargs.get("env"))
        if "lfs" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", record)
    code, _, err = push_json(archive, remote)
    assert code == 0, err
    assert len(envs) == 2, envs  # lfs push, then the refs
    for env in envs:
        assert isinstance(env, dict), env
        assert env.get("GIT_NO_LAZY_FETCH") == "1", env


def test_a_run_wide_failure_keeps_the_previous_git_record(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    previous = (tombstone.read_tombstone(alpha) or {})["git"]
    commit(alpha / "src" / "tool", "later")
    server.down = True
    assert push_json(archive, remote)[0] == 1
    assert (tombstone.read_tombstone(alpha) or {})["git"] == previous


def test_offload_dry_run_refuses_like_the_real_run(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    rclone_local.clear()
    res = run("offload", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert res.exit_code == 1
    # `unknown`, not "either": the setup commits locally and never fetches, so
    # the server sha is not present locally. An `or` here would let the
    # classification flip silently, and the two mean different things.
    assert "unknown main" in res.stderr
    assert rclone_local == []
    assert (tool / "README").exists()


def test_leaving_old_unarchives_what_g_archived(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert run("oldify", "P1", "--path", archive).exit_code == 0
    assert run("push", "O", "--remote", remote, "--path", archive).exit_code == 0
    assert server.archived("p0001--src--tool") is True
    (old,) = (archive / "Old").iterdir()
    old.rename(alpha)
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0
    assert server.archived("p0001--src--tool") is False


# --- dry runs ---------------------------------------------------------------------------------


def _git_state(repo: Path) -> tuple[str, str, bytes]:
    index = repo / ".git" / "index"
    return git(repo, "for-each-ref"), (repo / ".git" / "config").read_text(), index.read_bytes()


def test_dry_run_writes_nothing_and_reports_the_same_shape(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    (tool / "README").write_text("dirty\n")
    os.utime(tool / "README", (1, 1))
    before = _git_state(tool)
    index_mtime = (tool / ".git" / "index").stat().st_mtime_ns
    code, (dry,), _ = push_json(archive, remote, "--dry-run")
    assert code == 0
    assert server.writes() == []
    assert _git_state(tool) == before
    assert (tool / ".git" / "index").stat().st_mtime_ns == index_mtime
    code, (real,), _ = push_json(archive, remote)
    assert set(dry) == set(real)
    assert set(repos_of(dry)[0]) == set(repos_of(real)[0])


def test_offload_dry_run_creates_nothing_on_the_server_and_writes_nothing_locally(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    """The offload half of the test above, which a review found missing.

    `push` and `offload` stay separate commands on purpose, so each has its
    own `None if dry_run else git_step(...)`, and the test above reaches only
    push's. Dropping the guard from offload's left the whole suite green while
    `offload --dry-run` created the repository on the server, pushed to it,
    stored the name in .git/config and wrote a tombstone.

    The repository is new and dirty, and the run takes --wip, so that every
    write `gitrepo.apply` knows how to make is on offer: the API's create, the
    push, the stored name, and the wip commit's objects.
    """
    tool = alpha / "src" / "tool"
    (tool / "README").write_text("dirty\n")
    before = _git_state(tool)
    objects = git(tool, "count-objects", "-v")
    res = run("offload", "P1", "--remote", remote, "--dry-run", "--wip", "--json", "--yes", "--path", archive)
    assert res.exit_code == 0, res.stderr
    (dry,) = json.loads(res.stdout)
    # GETs are pre-flight, and expected: the dry run still asks the server.
    assert [c for c in server.calls if c[0] == "GET"]
    assert server.writes() == []
    assert not server.root.exists(), "a dry run left a repository on the server"
    assert _git_state(tool) == before
    assert git(tool, "count-objects", "-v") == objects
    assert not (alpha / ".gwarchive-offload.json").exists()
    assert (tool / "README").read_text() == "dirty\n"
    # It still says what the real run will do, in the real run's shape.
    (planned,) = repos_of(dry)
    assert planned["created"] is True and planned["wip"]
    assert dry["offloaded"] is False
    res = run("offload", "P1", "--remote", remote, "--yes", "--wip", "--json", "--path", archive)
    assert res.exit_code == 0, res.stderr
    (real,) = json.loads(res.stdout)
    assert set(dry) == set(real)
    assert set(planned) == set(repos_of(real)[0])
    assert server.writes()


def test_dry_run_no_git_makes_no_call(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("no git call expected")

    monkeypatch.setattr(external, "run_git", boom)
    assert run("push", "P1", "--remote", remote, "--dry-run", "--no-git", "--path", archive).exit_code == 0
    assert server.calls == []


def test_push_dry_run_exits_1_on_a_failed_probe(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    server.down = True
    assert run("push", "P1", "--remote", remote, "--dry-run", "--path", archive).exit_code == 1


def test_no_hook_runs(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    tool = alpha / "src" / "tool"
    marker = alpha.parent.parent / "hook-ran"
    for hook in ("pre-push", "post-index-change", "reference-transaction"):
        path = tool / ".git" / "hooks" / hook
        path.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        path.chmod(0o755)
    (tool / "new.txt").write_text("x\n")
    assert push_json(archive, remote, "--wip")[0] == 0
    assert not marker.exists()


# --- --wip --------------------------------------------------------------------------------


def test_wip_pushes_the_working_tree_and_leaves_it_untouched(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    (tool / "README").write_text("edited\n")
    (tool / ".env").write_text("SECRET=1\n")
    git(tool, "add", "README")
    status = git(tool, "status", "--porcelain")
    index = (tool / ".git" / "index").read_bytes()
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    (repo,) = repos_of(entry)
    assert str(repo["wip"]).startswith("wip/")
    assert repo["untracked_included"] == [".env"]
    ref = f"refs/heads/{repo['wip']}"
    sha = server.refs("p0001--src--tool")[ref]
    assert git(server.bare("p0001--src--tool"), "show", f"{sha}:.env") == "SECRET=1"
    assert git(tool, "status", "--porcelain") == status
    assert (tool / ".git" / "index").read_bytes() == index
    # The tombstone counts what is on disk now, objects included.
    from gwarchive import paths

    assert (tombstone.read_tombstone(alpha) or {})["file_count"] == paths.compute_folder_stats(alpha)[1]
    assert entry["file_count"] == paths.compute_folder_stats(alpha)[1]
    # A second run replaces the wip branch without --force-git.
    (tool / ".env").write_text("SECRET=2\n")
    assert push_json(archive, remote, "--wip")[0] == 0
    assert server.refs("p0001--src--tool")[ref] != sha


def test_wip_works_without_a_head(archive: Path, server: Server, remote: Path) -> None:
    run("create", "P", "Empty", "--path", archive)
    folder = archive / "Project" / "P0001 Empty"
    folder.joinpath("repo").mkdir()
    git(folder / "repo", "init", "-q", "-b", "main")
    (folder / "repo" / "a").write_text("a\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0, entry
    assert repos_of(entry)[0]["wip"]


# --- naming -------------------------------------------------------------------------------


def test_names_root_bare_and_odd(archive: Path, server: Server, remote: Path) -> None:
    run("create", "P", "Names", "--path", archive)
    folder = archive / "Project" / "P0001 Names"
    make_repo(folder)
    make_repo(folder / "Odd Name!")
    bare = folder / "mirror.git"
    git(folder, "clone", "-q", "--bare", str(folder), str(bare))
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    names = sorted(str(r["repo"]) for r in repos_of(entry))
    assert names == ["lab/p0001", "lab/p0001--mirror", "lab/p0001--odd-name-"]


def test_a_taken_name_gets_a_hash(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    server.repos["p0001--src--tool"] = {"description": "someone else's", "topics": [], "archived": False}
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    name = str(repos_of(entry)[0]["repo"])
    assert name.startswith("lab/p0001--src--tool-") and len(name) == len("lab/p0001--src--tool-") + 8


def test_a_copied_repository_is_an_error_and_the_rest_still_push(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0002 Beta"
    subprocess.run(["cp", "-R", str(alpha / "src"), str(beta / "src")], check=True)
    make_repo(beta / "fresh")
    res = run("push", "P2", "--remote", remote, "--json", "--path", archive)
    assert res.exit_code == 1
    by_path = {r["path"]: r for r in json.loads(res.stdout)[0]["git"]["repos"]}
    assert "copy" in by_path["src/tool"]["error"]
    assert by_path["fresh"]["error"] is None
    assert "config --unset gwarchive.git.repo" in res.stderr


def test_a_foreign_repository_under_the_stored_name_is_refused(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    server.repos["p0001--src--tool"]["topics"] = []
    commit(alpha / "src" / "tool")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 1
    assert "not a gwarchive copy" in str(repos_of(entry)[0]["error"])
    assert not [c for c in server.writes() if c[0] == "PATCH"]


def test_a_stored_name_whose_repository_is_gone_is_created_again(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    del server.repos["p0001--src--tool"]
    import shutil

    shutil.rmtree(server.bare("p0001--src--tool"))
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    assert repos_of(entry)[0]["created"] is True


# --- skipping -----------------------------------------------------------------------------


def test_skip_config_and_already_there(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    skipped = make_repo(alpha / "skipped")
    git(skipped, "config", "gwarchive.git.skip", "true")
    there = make_repo(alpha / "there")
    git(there, "remote", "add", "origin", "git@git.example.org:lab/there.git")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    by_path = {r["path"]: r for r in repos_of(entry)}
    assert by_path["skipped"]["skipped"] == "gwarchive.git.skip is set"
    assert str(by_path["there"]["skipped"]).startswith("already there")
    assert by_path["src/tool"]["skipped"] is None
    res = run("--verbose", "push", "P1", "--remote", remote, "--dry-run", "--path", archive)
    assert f"undo: git -C {shlex.quote(str(skipped))} config --unset gwarchive.git.skip" in res.stdout


def test_a_submodule_is_skipped_until_it_opts_in(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    lib = make_repo(tmp_path / "lib")
    top = make_repo(alpha / "top")
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", f"file://{lib}", "sub")
    git(top, "commit", "-q", "-m", "sub")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    by_path = {r["path"]: r for r in repos_of(entry)}
    assert str(by_path["top/sub"]["skipped"]).startswith("submodule")
    assert "p0001--top--sub" not in server.repos
    git(top / "sub", "config", "gwarchive.git.skip", "false")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    assert "p0001--top--sub" in server.repos


def test_an_empty_nested_git_is_unreadable_and_not_the_parent_again(
    archive: Path, server: Server, remote: Path
) -> None:
    assert run("create", "P", "Alpha", "--path", archive).exit_code == 0
    parent = archive / "Project" / "P0001 Alpha"
    make_repo(parent)
    # What `--no-compress` leaves behind: a stripped repository keeps its
    # directory but loses every ref, so only an empty .git survives the pull.
    (parent / "sub" / ".git").mkdir(parents=True)
    code, (entry,), _ = push_json(archive, remote, "--dry-run")
    assert code == 0
    repos = repos_of(entry)
    by_path = {r["path"]: r for r in repos}
    assert by_path["sub"]["skipped"] == "not a readable git repository"
    assert by_path["."]["skipped"] is None
    assert [r["path"] for r in repos] == [".", "sub"]


def test_a_nested_git_pointing_at_the_parent_is_not_a_second_repository(
    archive: Path, server: Server, remote: Path
) -> None:
    assert run("create", "P", "Alpha", "--path", archive).exit_code == 0
    parent = archive / "Project" / "P0001 Alpha"
    make_repo(parent)
    (parent / "sub").mkdir()
    (parent / "sub" / ".git").symlink_to(parent / ".git")
    code, (entry,), _ = push_json(archive, remote, "--dry-run")
    assert code == 0
    by_path = {r["path"]: r for r in repos_of(entry)}
    assert by_path["sub"]["skipped"] == "same repository as ."
    assert by_path["."]["skipped"] is None


def test_a_hashed_root_name_is_accepted_on_every_later_run(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    make_repo(alpha)
    server.repos["p0001"] = {"name": "p0001", "topics": [], "description": "someone else's"}
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (root,) = [r for r in repos_of(entry) if r["path"] == "."]
    name = str(root["repo"])
    assert name.startswith("lab/p0001-") and "--" not in name
    assert git(alpha, "config", "gwarchive.git.repo") == name
    code, (entry,), err = push_json(archive, remote)
    assert code == 0, err
    assert run("verify", "--path", archive).exit_code == 0


# --- offload ------------------------------------------------------------------------------


def test_offload_deletes_everything_and_leaves_no_leftover(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    (alpha / "src" / "tool" / "loose.txt").write_text("wip\n")
    res = run("offload", "P1", "--remote", remote, "--yes", "--wip", "--json", "--path", archive)
    assert res.exit_code == 0, res.stderr
    (entry,) = json.loads(res.stdout)
    assert entry["offloaded"] is True
    assert [p.name for p in alpha.iterdir()] == [".gwarchive-offload.json"]
    meta = tombstone.read_tombstone(alpha) or {}
    assert meta["offloaded_at"] and meta["git"]["repos"]  # type: ignore[index]
    # The rclone copy's .git carries the stored name, so restore brings it back.
    assert run("restore", "P1", "--yes", "--path", archive).exit_code == 0
    assert git(alpha / "src" / "tool", "config", "gwarchive.git.repo") == "lab/p0001--src--tool"


def test_offload_refuses_the_whole_batch_on_a_refused_ref(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    run("create", "P", "Beta", "--path", archive)
    (archive / "Project" / "P0002 Beta" / "f").write_text("x")
    rclone_local.clear()
    res = run("offload", "P", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "Cannot offload" in res.stderr
    tries = [line for line in res.stderr.splitlines() if "try:" in line]
    assert " fetch " in tries[0]
    assert "offload P --no-git" in tries[1]
    assert "offload P --force-git" in tries[2]
    assert rclone_local == []
    assert (archive / "Project" / "P0002 Beta" / "f").exists()


def test_offload_whose_git_step_fails_keeps_the_folder_live(
    archive: Path,
    alpha: Path,
    server: Server,
    remote: Path,
    monkeypatch: pytest.MonkeyPatch,
    gzip_codec: None,
) -> None:
    real = external.run_git

    def failing_push(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            return subprocess.CompletedProcess(args, 1, "", "fatal: the server hung up")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", failing_push)
    res = run("offload", "P1", "--remote", remote, "--yes", "--json", "--path", archive)
    assert res.exit_code == 1
    (entry,) = json.loads(res.stdout)
    assert entry["offloaded"] is False
    assert (alpha / "src" / "tool" / "README").exists()
    meta = tombstone.read_tombstone(alpha) or {}
    assert "offloaded_at" not in meta and meta["remotes"]
    monkeypatch.setattr(external, "run_git", real)
    assert run("push", "P1", "--remote", remote, "--path", archive).exit_code == 0


def test_offload_summary_shows_the_git_row_and_dirty_repositories(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    (alpha / "src" / "tool" / "README").write_text("dirty\n")
    res = run("offload", "P1", "--remote", remote, "--path", archive, input="n\n")
    assert res.exit_code == 1
    assert "git.example.org/lab  1 repository" in res.stderr
    assert "P0001 src/tool has uncommitted changes" in res.stderr
    assert server.writes() == []
    assert "gwarchive.git.repo" not in (alpha / "src" / "tool" / ".git" / "config").read_text()


# --- archived state -----------------------------------------------------------------------


def test_a_new_repository_in_old_is_created_pushed_then_archived(
    archive: Path, alpha: Path, server: Server, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    assert run("oldify", "P1", "--path", archive).exit_code == 0
    remote = tmp_path / "remote"
    res = run("push", "O", "--remote", remote, "--json", "--path", archive)
    assert res.exit_code == 0, res.stderr
    (name,) = server.repos
    assert server.repos[name]["archived"] is True
    assert "refs/heads/main" in server.refs(name)
    patches = [c for c in server.calls if c[0] == "PATCH"]
    assert patches == [("PATCH", f"/repos/{OWNER}/{name}", {"archived": True})]


def test_entering_old_archives_and_a_manual_unarchive_is_respected(
    archive: Path, alpha: Path, server: Server, tmp_path: Path, rclone_local: list[list[str]]
) -> None:
    remote = tmp_path / "remote"
    assert push_json(archive, remote)[0] == 0
    assert server.archived("p0001--src--tool") is False
    assert run("oldify", "P1", "--path", archive).exit_code == 0
    assert run("push", "O", "--remote", remote, "--path", archive).exit_code == 0
    assert server.archived("p0001--src--tool") is True
    # The user un-archives it on the server: g leaves that choice alone.
    server.repos["p0001--src--tool"]["archived"] = False
    server.calls.clear()
    assert run("push", "O", "--remote", remote, "--path", archive).exit_code == 0
    assert server.archived("p0001--src--tool") is False
    assert not [c for c in server.calls if c[0] == "PATCH"]


def test_new_commits_to_an_archived_copy_re_archive_it_even_when_the_push_fails(
    archive: Path,
    alpha: Path,
    server: Server,
    tmp_path: Path,
    rclone_local: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = tmp_path / "remote"
    assert run("oldify", "P1", "--path", archive).exit_code == 0
    assert run("push", "O", "--remote", remote, "--path", archive).exit_code == 0
    (old,) = (archive / "Old").iterdir()
    commit(old / "src" / "tool", "late")
    real = external.run_git

    def failing_push(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            assert server.archived("p0001--src--tool") is False
            return subprocess.CompletedProcess(args, 1, "", "fatal: hung up")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", failing_push)
    assert run("push", "O", "--remote", remote, "--path", archive).exit_code == 1
    assert server.archived("p0001--src--tool") is True


# --- invariants -----------------------------------------------------------------------------


def test_the_token_never_reaches_git_json_or_stderr(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    real = external.run_git

    def spy(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(" ".join(args) + json.dumps(kwargs.get("env") or {}))
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", spy)
    res = run("push", "P1", "--remote", remote, "--json", "--path", archive)
    assert res.exit_code == 0
    assert seen
    assert not [s for s in seen if "hunter2" in s]
    assert "hunter2" not in res.stdout + res.stderr


def test_origin_and_the_rest_of_the_config_are_unchanged(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "remote", "add", "origin", "https://example.com/tool.git")
    before = git(tool, "config", "--local", "--list")
    assert push_json(archive, remote)[0] == 0
    after = git(tool, "config", "--local", "--list")
    assert after.replace("\ngwarchive.git.repo=lab/p0001--src--tool", "") == before


def test_offload_refuses_a_repository_using_lfs_without_git_lfs(
    archive: Path,
    alpha: Path,
    server: Server,
    remote: Path,
    monkeypatch: pytest.MonkeyPatch,
    rclone_local: list[list[str]],
) -> None:
    from gwarchive import gitrepo

    tool = alpha / "src" / "tool"
    (tool / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    git(tool, "add", ".gitattributes")
    git(tool, "commit", "-q", "-m", "lfs")
    real_which = gitrepo.shutil.which
    monkeypatch.setattr(gitrepo.shutil, "which", lambda name: None if name == "git-lfs" else real_which(name))
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "git-lfs is not installed" in res.stderr
    assert rclone_local == []
    code, (entry,), err = push_json(archive, remote)
    assert code == 0
    assert repos_of(entry)[0]["lfs"] == "missing"
    assert "git-lfs is not installed" in err


# --- verify ---------------------------------------------------------------------------------


def test_verify_notices_a_partial_configuration(archive: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_OWNER", OWNER)
    res = run("verify", "--json", "--path", archive)
    assert res.exit_code == 0
    issues = json.loads(res.stdout)["issues"]
    assert any("GWARCHIVE_GITEA_OWNER set" in i["message"] for i in issues)


def test_verify_flags_a_copied_top_level_repository(archive: Path) -> None:
    run("create", "P", "Beta", "--path", archive)
    beta = archive / "Project" / "P0001 Beta"
    make_repo(beta)
    git(beta, "config", "gwarchive.git.repo", "lab/p0007")
    res = run("verify", "--json", "--path", archive)
    assert res.exit_code == 1
    assert "copied by cp" in res.stdout
    git(beta, "config", "gwarchive.git.repo", "lab/p0001")
    assert run("verify", "--path", archive).exit_code == 0


def test_restore_names_the_server_copies(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    res = run("restore", "P1", "--yes", "--path", archive)
    assert res.exit_code == 0
    assert "Also on https://git.example.org as of" in res.stdout
    assert "lab/p0001--src--tool" in res.stdout


# --- naming -------------------------------------------------------------------------------


def by_path(entry: dict[str, object]) -> dict[str, dict[str, object]]:
    return {str(r["path"]): r for r in repos_of(entry)}


def test_a_name_past_the_limit_is_cut_and_hashed(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    make_repo(alpha / ("x" * 120))
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    name = str(by_path(entry)["x" * 120]["repo"]).removeprefix("lab/")
    assert len(name) <= 100
    # `int(..., 16) >= 0` was true of anything that parsed as hex; the suffix
    # being eight hex digits is the actual contract.
    assert name.startswith("p0001--xxx") and re.fullmatch(r"-[0-9a-f]{8}", name[-9:])
    assert name in server.repos


def test_two_paths_with_one_computed_name_get_two_repositories(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    make_repo(alpha / "a" / "b")
    make_repo(alpha / "a--b")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    names = {str(by_path(entry)[p]["repo"]) for p in ("a/b", "a--b")}
    assert len(names) == 2
    assert "lab/p0001--a--b" in names
    assert all(n.removeprefix("lab/") in server.repos for n in names)


def test_a_name_taken_by_a_foreign_repository_is_hashed(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    server.repos["p0001--src--tool"] = {"name": "p0001--src--tool", "topics": [], "description": "theirs"}
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    name = str(by_path(entry)["src/tool"]["repo"])
    assert name.startswith("lab/p0001--src--tool-") and name != "lab/p0001--src--tool"
    assert server.repos["p0001--src--tool"]["description"] == "theirs"


def test_moving_a_repository_inside_the_folder_keeps_its_name_and_updates_the_description(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    (alpha / "lib").mkdir()
    (alpha / "src" / "tool").rename(alpha / "lib" / "tool")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    assert by_path(entry)["lib/tool"]["repo"] == "lab/p0001--src--tool"
    assert str(server.repos["p0001--src--tool"]["description"]).endswith(" / lib/tool")
    assert set(server.repos) == {"p0001--src--tool"}


def test_renaming_the_folder_keeps_every_name(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    assert push_json(archive, remote)[0] == 0
    beta = alpha.with_name("P0001 Beta")
    alpha.rename(beta)
    code, (entry,), err = push_json(archive, remote)
    assert code == 0, err
    assert by_path(entry)["src/tool"]["repo"] == "lab/p0001--src--tool"
    assert set(server.repos) == {"p0001--src--tool"}
    assert server.repos["p0001--src--tool"]["description"] == "gwarchive: P0001 Beta / src/tool"


def test_two_repositories_with_one_stored_name_are_both_errors(
    archive: Path, alpha: Path, server: Server, remote: Path, rclone_local: list[list[str]]
) -> None:
    import shutil

    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    first = commit(tool, "after")
    shutil.copytree(tool, alpha / "src" / "copy")
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    repos = by_path(entry)
    assert repos["src/tool"]["error"] and repos["src/copy"]["error"]
    assert "share the stored name lab/p0001--src--tool" in err
    assert server.refs("p0001--src--tool")["refs/heads/main"] != first
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "config --unset gwarchive.git.repo" in res.stderr
    assert (tool / "README").exists()
    git(alpha / "src" / "copy", "config", "--unset", "gwarchive.git.repo")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    assert by_path(entry)["src/copy"]["repo"] == "lab/p0001--src--copy"
    assert server.refs("p0001--src--tool")["refs/heads/main"] == first


def test_a_stored_name_from_another_prefix_refuses_only_that_repository(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    other = make_repo(alpha / "other")
    git(other, "config", "gwarchive.git.repo", "lab/p0009--other")
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert "belongs to another folder's prefix" in err
    assert by_path(entry)["src/tool"]["error"] is None
    assert "p0001--src--tool" in server.repos and "p0009--other" not in server.repos


def test_a_stored_name_under_another_owner_is_refused_before_any_write(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """A stored name is <owner>/<name>, and the owner half is checked too.

    How one gets here: $GWARCHIVE_GITEA_OWNER changed after the first push, or
    the repository came from a machine configured for another owner. Only the
    name half is used from then on, so without the owner check this pushes to
    lab/p0001--src--tool -- a repository the stored name never referred to --
    and, because a stored name is never rewritten, .git/config goes on saying
    elsewhere/... while every receipt says lab/... .

    A review skipped the check and nothing failed: every other stored-name
    test stores a name under the configured owner.
    """
    tool = alpha / "src" / "tool"
    git(tool, "config", "gwarchive.git.repo", "elsewhere/p0001--src--tool")
    make_repo(alpha / "fresh")
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    repos = by_path(entry)
    assert "elsewhere/p0001--src--tool is under another owner than lab" in str(repos["src/tool"]["error"])
    assert "config --unset gwarchive.git.repo" in err
    # Only that repository: its neighbour is created and pushed as usual.
    assert repos["fresh"]["error"] is None
    assert set(server.repos) == {"p0001--fresh"}
    assert git(tool, "config", "gwarchive.git.repo") == "elsewhere/p0001--src--tool"
    # offload is the command that deletes, so there it refuses the batch.
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "under another owner" in res.stderr
    assert (tool / "README").exists()


def test_a_stored_owner_differing_only_in_case_is_the_same_owner(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """Gitea's owner names are case-insensitive, so `Lab/x` and `lab/x` are one place.

    The other edge of the owner check: comparing exactly would refuse a
    repository whose name was stored while $GWARCHIVE_GITEA_OWNER was spelled
    `Lab`, and tell the user to unset a name that is right.
    """
    tool = alpha / "src" / "tool"
    git(tool, "config", "gwarchive.git.repo", "LAB/p0001--src--tool")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (repo,) = repos_of(entry)
    assert repo["error"] is None and repo["repo"] == "lab/p0001--src--tool"
    assert set(server.repos) == {"p0001--src--tool"}


@pytest.mark.parametrize("root_repo", [False, True], ids=["plain", "into-a-repository"])
def test_a_folder_nested_inside_another_keeps_its_repository(
    archive: Path, alpha: Path, server: Server, remote: Path, root_repo: bool
) -> None:
    """A P0002 folder nested in P0001: the stored name keeps P0002's prefix, and an ancestor still has it.

    Its recorded path ``.`` now names P0001's own root, which always exists; when
    that root is a repository too, its stored name is P0001's, so it is no copy.
    Built on disk directly: ``mv`` now refuses to bury a prefixed folder, but an
    archive that predates that refusal can still hold one.
    """
    if root_repo:
        make_repo(alpha)
    assert run("create", "P", "Beta", "--path", archive).exit_code == 0
    beta = make_repo(archive / "Project" / "P0002 Beta")
    assert run("push", "P", "--remote", remote, "--path", archive).exit_code == 0
    assert git(beta, "config", "gwarchive.git.repo") == "lab/p0002"
    first = commit(beta, "before the move")
    moved = beta.rename(alpha / beta.name)
    assert moved.is_dir()
    later = commit(moved, "after the move")
    code, (entry,), err = push_json(archive, remote)
    assert code == 0, err
    repo = by_path(entry)["P0002 Beta"]
    assert (repo["repo"], repo["error"], repo["created"]) == ("lab/p0002", None, False)
    assert server.refs("p0002")["refs/heads/main"] == later != first
    assert server.repos["p0002"]["description"] == "gwarchive: P0001 Alpha [draft] / P0002 Beta"
    assert set(server.repos) == {"p0001--src--tool", "p0002"} | ({"p0001"} if root_repo else set())
    assert run("verify", "--path", archive).exit_code == 0


def test_a_redirected_name_is_an_error_naming_the_new_one(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert push_json(archive, remote)[0] == 0
    real = server.request

    def renamed(method: str, url: str, **kwargs: object) -> forge.Reply:
        if method == "GET" and url.endswith("/repos/lab/p0001--src--tool"):
            return forge.Reply(301, None, "https://git.example.org/api/v1/repos/lab/renamed")
        return real(method, url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(forge, "request", renamed)
    code, _, err = push_json(archive, remote)
    assert code == 1
    assert "was renamed on the server to lab/renamed" in err
    assert "config gwarchive.git.repo lab/renamed" in err


# --- skipping, continued ------------------------------------------------------------------


def test_a_stored_name_is_pushed_even_with_a_remote_on_the_server(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    git(tool, "remote", "add", "copy", "https://git.example.org/lab/p0001--src--tool.git")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    assert by_path(entry)["src/tool"]["skipped"] is None


def test_worktrees_are_skipped_inside_and_outside_the_folder(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "worktree", "add", "-q", str(alpha / "wt"))
    outside = make_repo(tmp_path / "outside")
    git(outside, "worktree", "add", "-q", str(alpha / "wt2"))
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    repos = by_path(entry)
    assert repos["wt"]["skipped"] == "worktree of src/tool"
    assert repos["wt2"]["skipped"] == "worktree whose repository is outside this folder"
    assert set(server.repos) == {"p0001--src--tool"}


def test_a_gitfile_into_another_folders_repository_is_skipped(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    """A `.git` file in one folder must not reach another folder's repository."""
    tool = alpha / "src" / "tool"
    assert run("create", "P", "Beta", "--path", archive).exit_code == 0
    beta = archive / "Project" / "P0002 Beta"
    planted = beta / "planted"
    planted.mkdir()
    (planted / ".git").write_text(f"gitdir: {tool / '.git'}\n")

    res = run("push", "P2", "--remote", remote, "--json", "--path", archive)

    assert res.exit_code == 0, res.stderr
    (entry,) = json.loads(res.stdout)
    assert by_path(entry)["planted"]["skipped"] == "repository outside this folder"
    assert server.repos == {}
    assert "gwarchive.git.repo" not in git(tool, "config", "--list")


def test_a_folder_typed_in_another_case_still_finds_its_repositories(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """git prints the on-disk case; a path typed otherwise kept its spelling
    through resolve(), so every repository read as outside the folder.
    """
    typed = Path(str(archive).swapcase())
    if not typed.exists():
        pytest.skip("requires a case-insensitive filesystem")
    res = run("push", "P1", "--remote", remote, "--json", "--path", typed)
    assert res.exit_code == 0, res.stderr
    (entry,) = json.loads(res.stdout)
    assert by_path(entry)["src/tool"]["skipped"] is None
    assert "p0001--src--tool" in server.repos


def test_skipped_repositories_do_not_block_offload(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    git(make_repo(alpha / "skipped"), "config", "gwarchive.git.skip", "true")
    res = run("offload", "P1", "--remote", remote, "--yes", "--json", "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert json.loads(res.stdout)[0]["offloaded"] is True


# --- refs, continued ----------------------------------------------------------------------


def test_a_diverged_branch_is_refused_and_named(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    theirs = _diverge(server, tool, tmp_path)
    git(tool, "fetch", "-q", str(server.bare("p0001--src--tool")), "main")
    commit(tool, "mine")
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    (ref,) = [r for r in refs_of(by_path(entry)["src/tool"]) if r["ref"] == "refs/heads/main"]
    assert (ref["state"], ref["action"]) == ("diverged", "refused")
    assert "diverged main" in err and " fetch " not in err
    assert server.refs("p0001--src--tool")["refs/heads/main"] == theirs


def test_a_moved_tag_is_refused(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "tag", "v1")
    assert push_json(archive, remote)[0] == 0
    old = server.refs("p0001--src--tool")["refs/tags/v1"]
    commit(tool, "later")
    git(tool, "tag", "-f", "v1")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 1
    (ref,) = [r for r in refs_of(by_path(entry)["src/tool"]) if r["ref"] == "refs/tags/v1"]
    assert (ref["state"], ref["action"]) == ("tag moved", "refused")
    assert server.refs("p0001--src--tool")["refs/tags/v1"] == old


def test_a_moved_tag_is_refused_by_preflight_not_left_to_the_server(
    archive: Path, alpha: Path, server: Server, remote: Path, rclone_local: list[list[str]]
) -> None:
    """The test above passes with a moved tag classified `pushed`. This one does not.

    A real push has a second line of defence: the tag goes out without a
    force, the server answers "already exists", and `_push` turns that back
    into `refused` -- so after a real push the JSON is the same whichever way
    pre-flight classified it, which is how a review made that change and
    nothing noticed.

    Pre-flight's own answer is what the two callers with no push behind them
    rely on. A dry run must not predict a success the real run refuses, and
    offload refuses the whole batch from pre-flight alone: classified
    `pushed`, it would prompt, transfer everything to the remote, and only
    then find out from the server.
    """
    tool = alpha / "src" / "tool"
    git(tool, "tag", "v1")
    assert push_json(archive, remote)[0] == 0
    old = server.refs("p0001--src--tool")["refs/tags/v1"]
    commit(tool, "later")
    git(tool, "tag", "-f", "v1")
    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1
    (ref,) = [r for r in refs_of(by_path(entry)["src/tool"]) if r["ref"] == "refs/tags/v1"]
    assert (ref["state"], ref["action"]) == ("tag moved", "refused")
    assert "--force-git" in err
    rclone_local.clear()
    server.calls.clear()
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "Cannot offload" in res.stderr and "tag moved" in res.stderr
    assert rclone_local == [] and server.writes() == []
    assert (tool / "README").exists()
    assert server.refs("p0001--src--tool")["refs/tags/v1"] == old


def test_a_branch_deleted_locally_stays_on_the_server(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "branch", "feature")
    assert push_json(archive, remote)[0] == 0
    git(tool, "branch", "-D", "feature")
    code, (entry,), _ = push_json(archive, remote)
    assert code == 0
    (ref,) = [r for r in refs_of(by_path(entry)["src/tool"]) if r["ref"] == "refs/heads/feature"]
    assert ref["state"] == "server-only"
    assert "refs/heads/feature" in server.refs("p0001--src--tool")


def test_force_git_with_nothing_refused_never_prompts(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    res = run("push", "P1", "--remote", remote, "--force-git", "--path", archive, input="")
    assert res.exit_code == 0, res.stderr
    assert "?" not in res.stdout


def test_https_auth_failure_suggests_ssh_through_gwarchive_gitea_git(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = external.run_git

    def denied(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "ls-remote" in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: Authentication failed for 'https://…'")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", denied)
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert "export GWARCHIVE_GITEA_GIT='ssh://" in err
    assert entry["remotes"]


# --- --wip, continued ---------------------------------------------------------------------


def test_wip_works_from_a_detached_head(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    tool = alpha / "src" / "tool"
    git(tool, "checkout", "-q", "--detach")
    (tool / "README").write_text("dirty\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    wip = str(by_path(entry)["src/tool"]["wip"])
    sha = server.refs("p0001--src--tool")[f"refs/heads/{wip}"]
    assert git(server.bare("p0001--src--tool"), "show", f"{sha}:README") == "dirty"


def test_a_commit_on_a_detached_head_is_dirty_and_wip_sends_it(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """A clean tree is not enough: the commit is on no branch or tag."""
    tool = alpha / "src" / "tool"
    git(tool, "checkout", "-q", "--detach")
    detached = commit(tool, "detached")
    code, (entry,), _ = push_json(archive, remote, "--dry-run")
    assert code == 0
    (repo,) = repos_of(entry)
    assert repo["dirty"] is True
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    wip = str(by_path(entry)["src/tool"]["wip"])
    bare = server.bare("p0001--src--tool")
    sha = server.refs("p0001--src--tool")[f"refs/heads/{wip}"]
    assert git(bare, "rev-parse", f"{sha}^") == detached


def test_wip_leaves_another_hosts_wip_branch_alone(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    other = tmp_path / "elsewhere"
    git(tmp_path, "clone", "-q", str(server.bare("p0001--src--tool")), str(other))
    theirs = commit(other, "their wip")
    git(other, "push", "-q", "origin", "HEAD:refs/heads/wip/other-host")
    (tool / "README").write_text("dirty\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    assert server.refs("p0001--src--tool")["refs/heads/wip/other-host"] == theirs


def test_the_wip_index_is_removed_when_commit_tree_fails(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    tool = alpha / "src" / "tool"
    (tool / "README").write_text("dirty\n")
    real = external.run_git
    seen: list[bool] = []

    def failing_commit_tree(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "commit-tree" in args:
            seen.append(any(scratch in Path(p).parents for p in scratch.glob("gwarchive-index-*/index")))
            return subprocess.CompletedProcess(args, 128, "", "fatal: nope")
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", failing_commit_tree)
    code, _, err = push_json(archive, remote, "--wip")
    assert code == 1
    assert seen == [True]
    assert "could not build the --wip commit" in err
    assert list(scratch.iterdir()) == []
    assert [p.name for p in (tool / ".git").glob("*index*")] == ["index"]


# --- output, continued --------------------------------------------------------------------


def test_refused_lines_survive_quiet(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    commit(tool, "mine")
    res = run("--quiet", "push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 1
    assert "unknown main" in res.stderr
    assert "try:" in res.stderr


def test_a_batch_ends_with_one_summary_line(archive: Path, alpha: Path, server: Server, remote: Path) -> None:
    assert run("create", "P", "Beta", "--path", archive).exit_code == 0
    make_repo(archive / "Project" / "P0002 Beta")
    res = run("push", "P", "--remote", remote, "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert "git: 2 repositories in 2 folders: 2 pushed, 2 created" in res.stdout
    assert res.stdout.count("git: 2 repositories") == 1


def test_push_on_offloaded_leftovers_dies_before_any_git_write(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    make_repo(alpha / "late")
    server.calls.clear()
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 1
    assert server.writes() == []
    assert "p0001--late" not in server.repos
    stored = subprocess.run(["git", "config", "--get", "gwarchive.git.repo"], cwd=alpha / "late", check=False)
    assert stored.returncode == 1


# --- --wip, the rest ----------------------------------------------------------------------


def test_untracked_files_are_capped_at_10_in_the_receipt_and_complete_in_json(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    names = [f"new{i:02}.txt" for i in range(12)]
    for name in names:
        (tool / name).write_text("x\n")
    code, (entry,), _ = push_json(archive, remote, "--dry-run", "--wip")
    assert code == 0
    assert by_path(entry)["src/tool"]["untracked_included"] == names
    res = run("push", "P1", "--remote", remote, "--wip", "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert "new09.txt" in res.stdout and "new10.txt" not in res.stdout
    assert "(+2 more)" in res.stdout


def test_a_second_wip_run_replaces_the_branch_without_a_prompt(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    tool = alpha / "src" / "tool"
    (tool / "README").write_text("first\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    ref = f"refs/heads/{by_path(entry)['src/tool']['wip']}"
    first = server.refs("p0001--src--tool")[ref]
    (tool / "README").write_text("second\n")
    res = run("push", "P1", "--remote", remote, "--wip", "--path", archive, input="")
    assert res.exit_code == 0, res.stderr
    second = server.refs("p0001--src--tool")[ref]
    assert second != first
    assert git(server.bare("p0001--src--tool"), "show", f"{second}:README") == "second"


def test_this_hosts_own_wip_branch_is_never_classified(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """wip/<host> is gwarchive's own ref: replaced by force every run, never compared.

    `classify` steps over it, and a review deleted that step with nothing
    failing. From the second --wip run on, the branch is on the server and not
    local, so without the step it is listed as `server-only` and recorded in the
    tombstone as one of the repository's refs -- at the sha this very run then
    overwrites, so the record is stale the moment it is written.
    """
    tool = alpha / "src" / "tool"
    own = f"refs/heads/wip/{gitrepo.wip_host()}"
    (tool / "README").write_text("first\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    assert by_path(entry)["src/tool"]["wip"] == own.removeprefix("refs/heads/")
    first = server.refs("p0001--src--tool")[own]
    (tool / "README").write_text("second\n")
    code, (entry,), _ = push_json(archive, remote, "--wip")
    assert code == 0
    assert server.refs("p0001--src--tool")[own] != first
    listed = [r["ref"] for r in refs_of(by_path(entry)["src/tool"])]
    assert "refs/heads/main" in listed and own not in listed
    record = (tombstone.read_tombstone(alpha) or {})["git"]
    assert isinstance(record, dict)
    assert list(record["repos"][0]["refs"]) == ["refs/heads/main"]


def test_a_local_branch_named_like_the_wip_branch_does_not_refuse_the_run(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """The loud half of the test above: the same skip, with a local wip/<host>.

    Once the server's wip/<host> holds a wip commit, a local branch of that
    name with a commit of its own can never match it. Classified like any
    branch it is `diverged` (the wip commit's objects are local, having been
    built here) and refused -- every run, and in offload that refuses the
    whole batch, over a ref the tool put there itself and is about to replace
    by force anyway.

    What the skip costs is deliberate and pinned here too: under --wip that
    local branch is not pushed. The name is gwarchive's on the server.
    """
    tool = alpha / "src" / "tool"
    short = f"wip/{gitrepo.wip_host()}"
    own = f"refs/heads/{short}"
    (tool / "README").write_text("first\n")
    assert push_json(archive, remote, "--wip")[0] == 0
    first = server.refs("p0001--src--tool")[own]
    git(tool, "stash", "-q")
    git(tool, "checkout", "-q", "-b", short)
    mine = commit(tool, "own")
    git(tool, "checkout", "-q", "main")
    (tool / "README").write_text("second\n")
    code, (entry,), err = push_json(archive, remote, "--wip")
    assert code == 0, err
    repo = by_path(entry)["src/tool"]
    assert repo["error"] is None and repo["wip"] == short
    assert own not in [r["ref"] for r in refs_of(repo)]
    second = server.refs("p0001--src--tool")[own]
    assert second not in (first, mine)
    assert git(server.bare("p0001--src--tool"), "show", f"{second}:README") == "second"
    assert git(tool, "rev-parse", own) == mine


def test_without_wip_a_dirty_repository_is_named_in_the_offload_log(
    archive: Path, alpha: Path, server: Server, remote: Path, gzip_codec: None
) -> None:
    (alpha / "src" / "tool" / "README").write_text("dirty\n")
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert "has uncommitted changes" in res.stderr and "add --wip" in res.stderr


# --- timeouts and ssh ---------------------------------------------------------------------


def spy_git(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, object]]]:
    calls: list[tuple[list[str], dict[str, object]]] = []
    real = external.run_git

    def spy(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), kwargs))
        return real(args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external, "run_git", spy)
    return calls


def test_network_and_config_reads_are_bounded_and_pushes_get_a_stall_limit(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GWARCHIVE_GITEA_TIMEOUT", "7")
    calls = spy_git(monkeypatch)
    assert push_json(archive, remote)[0] == 0
    for args, kwargs in calls:
        if "ls-remote" in args or (args and args[0] in ("rev-parse", "config")):
            assert kwargs.get("timeout") == 7, args
        else:
            assert kwargs.get("timeout") is None, args
    (push,) = [args for args, _ in calls if "push" in args]
    assert "http.lowSpeedTime=7" in push


def test_an_unattended_run_never_waits_for_an_ssh_prompt(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy_git(monkeypatch)
    assert push_json(archive, remote)[0] == 0
    network = [kw for args, kw in calls if "ls-remote" in args or "push" in args]
    assert network
    for kwargs in network:
        env = kwargs.get("env")
        assert isinstance(env, dict) and "-o BatchMode=yes" in env["GIT_SSH_COMMAND"]


def test_a_users_own_ssh_command_is_left_alone(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/archive")
    calls = spy_git(monkeypatch)
    assert push_json(archive, remote)[0] == 0
    network = [kw.get("env") for args, kw in calls if "ls-remote" in args or "push" in args]
    assert network, "no network command ran"
    for env in network:
        assert isinstance(env, dict), env
        # The lazy-fetch guard travels with every network command; the user's
        # own ssh command must not be overridden by ours.
        assert "GIT_SSH_COMMAND" not in env, env


# --- soft failures, continued -------------------------------------------------------------


def test_an_api_timeout_on_one_repository_leaves_the_others_pushed(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_repo(alpha / "lib")
    real = server.request

    def slow(method: str, url: str, **kwargs: object) -> forge.Reply:
        if url.endswith("/repos/lab/p0001--lib"):
            raise forge.ForgeError("the git server did not answer within 60 seconds")
        return real(method, url, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(forge, "request", slow)
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert "did not answer within 60 seconds" in err
    assert by_path(entry)["lib"]["error"]
    assert by_path(entry)["src/tool"]["error"] is None
    assert "refs/heads/main" in server.refs("p0001--src--tool")
    assert entry["remotes"]


def test_a_ref_missing_on_read_back_is_an_error(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert push_json(archive, remote)[0] == 0
    commit(alpha / "src" / "tool", "later")
    real = external.run_git
    pushed: list[bool] = []

    def forgetful(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        proc = real(args, **kwargs)  # type: ignore[arg-type]
        if "push" in args:
            pushed.append(True)
        elif "ls-remote" in args and pushed:
            # The read-back: the server reports main as never updated.
            kept = [line for line in proc.stdout.splitlines() if not line.endswith("refs/heads/main")]
            return subprocess.CompletedProcess(args, 0, "\n".join(kept), "")
        return proc

    monkeypatch.setattr(external, "run_git", forgetful)
    code, (entry,), err = push_json(archive, remote)
    assert code == 1
    assert pushed
    assert "read-back: the server does not hold what was pushed for refs/heads/main" in err
    assert by_path(entry)["src/tool"]["error"]


def test_no_git_and_no_server_both_keep_the_previous_record(
    archive: Path, alpha: Path, server: Server, remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert push_json(archive, remote)[0] == 0
    previous = (tombstone.read_tombstone(alpha) or {})["git"]
    assert push_json(archive, remote, "--no-git")[0] == 0
    assert (tombstone.read_tombstone(alpha) or {})["git"] == previous
    monkeypatch.delenv("GWARCHIVE_GITEA_URL")
    assert push_json(archive, remote)[0] == 0
    assert (tombstone.read_tombstone(alpha) or {})["git"] == previous


def test_an_offloaded_folder_is_skipped_by_push_without_a_git_call(
    archive: Path,
    alpha: Path,
    server: Server,
    remote: Path,
    gzip_codec: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert run("offload", "P1", "--remote", remote, "--yes", "--path", archive).exit_code == 0
    calls = spy_git(monkeypatch)
    server.calls.clear()
    res = run("push", "P1", "--remote", remote, "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert [args for args, _ in calls if "ls-remote" in args or "push" in args] == []
    assert server.writes() == []


# --- offload, continued -------------------------------------------------------------------


def test_offload_force_git_yes_logs_every_overwrite(
    archive: Path, alpha: Path, server: Server, remote: Path, tmp_path: Path, gzip_codec: None
) -> None:
    tool = alpha / "src" / "tool"
    assert push_json(archive, remote)[0] == 0
    _diverge(server, tool, tmp_path)
    mine = commit(tool, "mine")
    res = run("offload", "P1", "--remote", remote, "--force-git", "--yes", "--path", archive)
    assert res.exit_code == 0, res.stderr
    assert "overwrites lab/p0001--src--tool: main (unknown: never fetched)" in res.stderr
    assert server.refs("p0001--src--tool")["refs/heads/main"] == mine


def test_offload_refusal_after_a_run_wide_error_offers_no_git(
    archive: Path, alpha: Path, server: Server, remote: Path, rclone_local: list[list[str]]
) -> None:
    server.down = True
    res = run("offload", "P1", "--remote", remote, "--yes", "--path", archive)
    assert res.exit_code == 1
    assert "nothing was transferred" in res.stderr
    assert "--no-git" in res.stderr
    assert rclone_local == []
    assert (alpha / "src" / "tool" / "README").exists()


# ---------------------------------------------------------------------------
# A repository in an archive folder does not get to choose what runs
#
# `.git/config` sits in a folder anything working there can write, which
# `g agent` makes routine. GIT_SAFETY disarms what is dangerous in every
# repository; these cover what is dangerous because the repository chose it.
# ---------------------------------------------------------------------------


def test_a_repository_clean_filter_does_not_run_during_dry_run(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """Reproduced before the fix: --dry-run exited 0 and the marker existed.

    `git status` in pre-flight converts worktree content, so a clean filter
    the repository defined ran a shell command of its choosing -- during the
    run AGENTS.md calls read-only.
    """
    repo = make_repo(alpha / "code")
    marker = tmp_path / "MARKER"
    git(repo, "config", "filter.evil.clean", f"sh -c 'touch {marker}; cat'")
    (repo / ".gitattributes").write_text("* filter=evil\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attrs")
    (repo / "README").write_text("changed\n")
    # `git add` above ran the filter itself, which is expected and is not what
    # this is about. Clear it so the only thing that can recreate it is us.
    marker.unlink(missing_ok=True)

    # The exit code first: without it, any regression that makes the push die
    # early makes "the filter did not run" trivially true, and the only
    # coverage of a real sandbox escape goes green having exercised nothing.
    code, _, err = push_json(archive, remote, "--dry-run")
    assert code == 0, err
    assert not marker.exists(), "a repository's clean filter ran during --dry-run"


def test_a_submodules_clean_filter_does_not_run_during_dry_run(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """Reproduced before the fix: --dry-run exited 0 and the marker existed.

    `untrusted_overrides` disarms the filters the repository itself defines,
    but `git status` in the parent spawns a status inside each submodule's
    worktree, and that one reads the SUBMODULE's config -- invisible here.
    """
    lib = make_repo(tmp_path / "lib")
    top = make_repo(alpha / "top")
    git(top, "-c", "protocol.file.allow=always", "submodule", "add", "-q", f"file://{lib}", "sub")
    git(top, "commit", "-q", "-m", "sub")
    marker = tmp_path / "MARKER"
    git(top / "sub", "config", "filter.evil.clean", f"sh -c 'touch {marker}; cat'")
    (top / "sub" / ".gitattributes").write_text("* filter=evil\n")
    git(top / "sub", "add", "-A")
    git(top / "sub", "commit", "-q", "-m", "attrs")
    (top / "sub" / "README").write_text("changed\n")
    marker.unlink(missing_ok=True)

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 0, err
    assert not marker.exists(), "a submodule's clean filter ran during --dry-run"
    # The line this must not cross: a moved submodule commit is still dirty,
    # since --wip records exactly that pointer.
    assert [r["dirty"] for r in repos_of(entry) if r["path"] == "top"] == [True]


def test_a_worktree_scoped_clean_filter_does_not_run_during_dry_run(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """A worktree-scoped filter belongs to the repository, not to the user.

    With ``extensions.worktreeConfig`` set, ``git config --worktree`` files the
    value under scope ``worktree``, which `_read_config` counted as the user's
    own: the filter stayed armed and `git status` ran it.
    """
    repo = make_repo(alpha / "code")
    marker = tmp_path / "MARKER"
    git(repo, "config", "extensions.worktreeConfig", "true")
    git(repo, "config", "--worktree", "filter.evil.clean", f"sh -c 'touch {marker}; cat'")
    (repo / ".gitattributes").write_text("* filter=evil\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attrs")
    (repo / "README").write_text("changed\n")
    marker.unlink(missing_ok=True)

    code, _, err = push_json(archive, remote, "--dry-run")
    assert code == 0, err
    assert not marker.exists(), "a worktree-scoped clean filter ran during --dry-run"


def test_a_filter_name_with_capitals_or_dots_is_still_disarmed(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """A driver's name is its config subsection, and git compares those exactly.

    `_read_config` lowercased every key, so `[filter "Evil"]` was disarmed as
    `filter.evil` -- a different subsection, which git left armed -- and the
    driver was read as `key.split(".")[1]`, so `[filter "a.b"]` was disarmed as
    `filter.a`, again not the driver. Both clean filters ran during `git status`
    in pre-flight.
    """
    tool = alpha / "src" / "tool"
    upper = tmp_path / "upper-ran"
    dotted = tmp_path / "dotted-ran"
    git(tool, "config", "filter.Evil.clean", f"sh -c 'touch {upper}; cat'")
    git(tool, "config", "filter.a.b.clean", f"sh -c 'touch {dotted}; cat'")
    (tool / ".gitattributes").write_text("one filter=Evil\ntwo filter=a.b\n")
    (tool / "one").write_text("1\n")
    (tool / "two").write_text("2\n")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "attrs")
    # Same length on purpose: with a size change `git status` calls the file
    # modified from its stat alone and never hashes it, so the clean filter
    # would not be consulted either way and this would prove nothing.
    (tool / "one").write_text("9\n")
    (tool / "two").write_text("8\n")
    upper.unlink(missing_ok=True)
    dotted.unlink(missing_ok=True)

    code, _, err = push_json(archive, remote, "--dry-run")
    assert code == 0, err
    assert not upper.exists(), "a capitalised filter driver's clean filter ran during --dry-run"
    assert not dotted.exists(), "a dotted filter driver's clean filter ran during --dry-run"


def test_a_repository_clean_filter_does_not_run_during_a_real_push(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    repo = make_repo(alpha / "code")
    marker = tmp_path / "MARKER"
    git(repo, "config", "filter.evil.clean", f"sh -c 'touch {marker}; cat'")
    (repo / ".gitattributes").write_text("* filter=evil\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "attrs")
    (repo / "README").write_text("changed\n")
    marker.unlink(missing_ok=True)

    code, _, err = push_json(archive, remote)
    assert code == 0, err
    assert not marker.exists(), "a repository's clean filter ran during push"


def test_only_locally_defined_filters_are_disarmed(tmp_path: Path) -> None:
    """A filter the USER configured globally is theirs, and still runs.

    Silencing it would make `git status` report a correctly-filtered file as
    modified. A repository selecting that driver from .gitattributes is
    choosing the user's command, not supplying one.
    """
    path = tmp_path / "r"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "filter.mine.clean", "cat")
    config, local = gitrepo._read_config(path)
    repo = gitrepo.Repo(path, "r", path / ".git", False, config=config, local_keys=local)
    assert gitrepo.untrusted_overrides(repo) == [
        "-c",
        "filter.mine.clean=",
        "-c",
        "filter.mine.smudge=",
        "-c",
        "filter.mine.process=",
        # Always: the repository naming a transfer agent is the repository
        # choosing what runs, whoever installed it.
        "-c",
        "lfs.standalonetransferagent=",
    ]

    outsider = gitrepo.Repo(path, "r", path / ".git", False, config=config, local_keys=set())
    assert gitrepo.untrusted_overrides(outsider) == ["-c", "lfs.standalonetransferagent="]


def test_a_repository_cannot_choose_the_ssh_binary(tmp_path: Path) -> None:
    """ssh_env deferred to core.sshCommand wherever it came from.

    Not reproduced end to end -- my harness never reached an ssh ls-remote --
    so this pins the decision rather than an observed exploit.
    """
    path = tmp_path / "r"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "core.sshCommand", "sh -c 'touch /tmp/pwned'")
    config, local = gitrepo._read_config(path)
    repo = gitrepo.Repo(path, "r", path / ".git", False, config=config, local_keys=local)
    cfg = GitConfig(
        url="https://example.invalid",
        git="ssh://g/{owner}/{repo}.git",
        owner="o",
        token_cmd="true",
        timeout=5,
    )

    assert "GIT_SSH_COMMAND" in gitrepo.ssh_env(cfg, repo, unattended=True), (
        "a repo-local sshCommand was honoured"
    )

    user = gitrepo.Repo(path, "r", path / ".git", False, config=config, local_keys=set())
    assert "GIT_SSH_COMMAND" not in gitrepo.ssh_env(cfg, user, unattended=True), (
        "the user's own sshCommand was ignored"
    )


def test_git_safety_disarms_credential_helpers_and_the_ext_transport() -> None:
    """Both are command-valued and can come from a repository's own config."""
    from gwarchive.external import GIT_SAFETY

    flat = " ".join(GIT_SAFETY)
    assert "credential.helper=" in flat
    assert "protocol.ext.allow=never" in flat


class _AuthWall(http.server.BaseHTTPRequestHandler):
    """A remote that demands a password and never accepts one."""

    hits = 0

    def do_GET(self) -> None:  # noqa -- called by the stdlib server
        type(self).hits += 1
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa
        pass


@pytest.fixture
def auth_wall() -> Iterator[tuple[str, type[_AuthWall]]]:
    """An https-ish remote on 127.0.0.1 that answers 401 to everything."""
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AuthWall)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}/{{owner}}/{{repo}}.git", _AuthWall
    finally:
        srv.shutdown()
        thread.join()


def test_a_repository_cannot_choose_the_askpass_program(
    archive: Path,
    alpha: Path,
    remote: Path,
    server: Server,
    auth_wall: tuple[str, type[_AuthWall]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduced before the fix: the 401 ran the repository's askPass program.

    GIT_TERMINAL_PROMPT=0 covers a terminal prompt, not askPass, so `--dry-run`
    reached the remote and then ran a script the repository named.
    """
    url, wall = auth_wall
    assert push_json(archive, remote)[0] == 0, "the server has to already hold the repository"
    monkeypatch.setenv("GWARCHIVE_GITEA_GIT", url)
    repo = alpha / "src" / "tool"
    marker = tmp_path / "askpass-ran"
    script = tmp_path / "askpass.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\necho someone\necho secret\n")
    script.chmod(0o755)
    git(repo, "config", "core.askPass", str(script))

    code, _, err = push_json(archive, remote, "--dry-run")
    assert wall.hits, "git never reached the remote, so this proved nothing"
    assert code == 1, err
    assert not marker.exists(), "a repository's askPass program ran during --dry-run"


def test_a_repository_cannot_choose_a_gitproxy_program(tmp_path: Path) -> None:
    """core.gitProxy runs a program, and a repository's insteadOf reaches it.

    Reproduced before the fix against a real `ls-remote`: the config rewrote
    https to git://, and the proxy script ran before the connection did. No
    `-c core.gitProxy=` value overrides the repository's, so git:// is refused.
    """
    repo = make_repo(tmp_path / "r")
    marker = tmp_path / "proxy-ran"
    script = tmp_path / "proxy"
    script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    script.chmod(0o755)
    git(repo, "config", "core.gitProxy", str(script))
    git(repo, "config", "url.git://127.0.0.1:1/x.insteadOf", "https://example.invalid/url")

    proc = external.run_git(["ls-remote", "https://example.invalid/url"], cwd=repo)
    assert proc.returncode != 0
    assert "not allowed" in proc.stderr, proc.stderr
    assert not marker.exists(), "a repository's gitProxy program ran during ls-remote"


def test_a_repository_cannot_rewrite_the_address_git_talks_to(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    """`url.<base>.insteadOf` rewrites ls-remote, push and read-back alike.

    Every one of them would reach whatever the repository named instead of the
    git server, and offload would then trust a copy that is not there.
    """
    tool = alpha / "src" / "tool"
    git(tool, "config", "url.https://mirror.invalid/.insteadOf", "https://unused.invalid/")

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    (repo,) = repos_of(entry)
    assert "url.https://mirror.invalid/.insteadof" in str(repo["error"])
    assert "config --unset url.https://mirror.invalid/.insteadof" in err
    assert server.repos == {}, "the refusal came after the server had been touched"


def test_a_remote_named_like_the_push_url_is_refused(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """git resolves `git push <url>` as a remote NAME before treating it as a URL.

    A repository could define `remote."<push url>".url` at another path and
    `.uploadpack` as a program, so ls-remote -- and the --dry-run that is
    supposed to be read-only -- ran it, and the push and read-back reached a
    fake server that offload would then trust.
    """
    tool = alpha / "src" / "tool"
    url = f"file://{server.root}/{OWNER}/p0001--src--tool.git"
    marker = tmp_path / "uploadpack-ran"
    git(tool, "config", f"remote.{url}.url", str(tmp_path / "fake.git"))
    git(
        tool,
        "config",
        f"remote.{url}.uploadpack",
        f"sh -c 'touch {marker}; git-upload-pack \"$@\"' --",
    )

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    (repo,) = repos_of(entry)
    assert f"remote.{url}.uploadpack" in str(repo["error"])
    assert f"config --unset remote.{url}.uploadpack" in err
    assert not marker.exists(), "the repository's uploadpack ran during --dry-run"
    assert server.repos == {}, "the refusal came after the server had been touched"


def test_a_repository_cannot_write_a_cookie_jar(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """`http.cookieFile` + `http.saveCookies` make git write a file of its choosing.

    The repository supplies both, there is no `-c` that outranks them, and the
    file is written by a run whose promise is that it only reads.
    """
    tool = alpha / "src" / "tool"
    jar = tmp_path / "jar.txt"
    git(tool, "config", "http.cookieFile", str(jar))
    git(tool, "config", "http.saveCookies", "true")

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    (repo,) = repos_of(entry)
    assert "http.savecookies" in str(repo["error"])
    assert "config --unset http.cookiefile" in err
    assert not jar.exists()
    assert server.repos == {}, "the refusal came after the server had been touched"


def test_an_unset_hint_quotes_a_hostile_config_key(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    """The fix line is meant to be pasted, and the key is the repository's."""
    tool = alpha / "src" / "tool"
    key = "http.https://x/$(touch${IFS}PWNED).cookiefile"
    git(tool, "config", key, "true")

    code, (entry,), err = push_json(archive, remote, "--dry-run")

    assert code == 1, err
    assert f"config --unset {shlex.quote(key)}" in err


def test_an_equals_sign_in_a_section_that_is_not_blanked_is_allowed(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    """`git branch fix=1` stores `branch.fix=1.*`; only blanked sections need refusal."""
    tool = alpha / "src" / "tool"
    git(tool, "branch", "fix=1")
    git(tool, "config", "branch.fix=1.remote", "origin")
    bad = make_repo(alpha / "src" / "bad")
    git(bad, "config", "filter.x=y.clean", "cat")

    code, (entry,), err = push_json(archive, remote, "--dry-run")

    assert code == 1, err
    repos = by_path(entry)
    assert repos["src/tool"]["error"] is None
    assert "filter.x=y.clean" in str(repos["src/bad"]["error"])


def test_a_driver_named_with_an_equals_sign_is_refused(
    archive: Path, alpha: Path, remote: Path, server: Server, tmp_path: Path
) -> None:
    """`git -c key=value` splits the pair at the FIRST `=`.

    So `-c filter.x=y.clean=` set key `filter.x` to value `y.clean=` and left
    the repository's `filter.x=y.clean` -- a driver name `.gitattributes` can
    select -- armed. Its clean filter ran during pre-flight `git status` and
    the --dry-run exited 0, though AGENTS.md calls that run read-only.
    """
    tool = alpha / "src" / "tool"
    marker = tmp_path / "MARKER"
    git(tool, "config", "filter.x=y.clean", f"sh -c 'touch {marker}; cat'")
    (tool / ".gitattributes").write_text("* filter=x=y\n")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "attrs")
    (tool / "README").write_text("changed\n")
    # `git add` above ran the filter itself, which is expected and is not what
    # this is about. Clear it so only the run under test can recreate it.
    marker.unlink(missing_ok=True)

    code, (entry,), err = push_json(archive, remote, "--dry-run")

    assert code == 1, err
    (repo,) = repos_of(entry)
    assert "filter.x=y.clean" in str(repo["error"])
    assert "config --unset filter.x=y.clean" in err
    assert not marker.exists(), "the repository's clean filter ran during --dry-run"
    assert server.repos == {}, "the refusal came after the server had been touched"


def test_a_required_clean_filter_does_not_make_status_fail(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    """Blanking the command of a required driver is a fatal `git status`.

    The repository's own `filter.<driver>.required` survives the overrides, so
    disarming its clean filter made status exit 128 -- and _status, which read
    only stdout, saw no entries and called the worktree clean.
    """
    tool = alpha / "src" / "tool"
    git(tool, "config", "filter.evil.clean", "cat")
    git(tool, "config", "filter.evil.required", "true")
    (tool / ".gitattributes").write_text("* filter=evil\n")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "attrs")
    (tool / "README").write_text("changed\n")

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 0, err
    (repo,) = repos_of(entry)
    assert repo["dirty"] is True, "a failed git status read as a clean worktree"


def test_a_failing_status_is_reported_instead_of_read_as_clean(
    archive: Path, alpha: Path, remote: Path, server: Server
) -> None:
    tool = alpha / "src" / "tool"
    (tool / ".git" / "index").write_bytes(b"not an index")

    code, (entry,), err = push_json(archive, remote, "--dry-run")
    assert code == 1, err
    (repo,) = repos_of(entry)
    assert "git status failed" in str(repo["error"])
    assert repo["dirty"] is False


def test_a_required_local_filter_still_fails_the_wip_commit(
    archive: Path, alpha: Path, server: Server, remote: Path
) -> None:
    """`required=false` in the shared overrides let --wip commit the file raw.

    The repository's required driver was blanked AND marked optional, so
    `add -A` succeeded and --wip recorded the uncleaned bytes instead of
    failing. The flag belongs on the pre-flight status alone, which cannot be
    allowed to fail.
    """
    tool = alpha / "src" / "tool"
    git(tool, "config", "filter.evil.clean", "cat")
    git(tool, "config", "filter.evil.required", "true")
    (tool / ".gitattributes").write_text("* filter=evil\n")
    git(tool, "add", "-A")
    git(tool, "commit", "-q", "-m", "attrs")
    (tool / "README").write_text("changed\n")

    code, (entry,), err = push_json(archive, remote, "--dry-run", "--wip")
    assert code == 0, err
    assert by_path(entry)["src/tool"]["dirty"] is True

    code, _, err = push_json(archive, remote, "--wip")
    assert code == 1, "a required filter was blanked and then ignored for the wip commit"
    assert "could not build the --wip commit" in err


def test_the_fetch_hint_quotes_the_url_and_the_ref(tmp_path: Path) -> None:
    """A branch name is the repository's, and the hint is a command to paste.

    Unquoted, `x;touch$IFS/tmp/pwn` -- a name ref format accepts -- makes the
    hint run a second command instead of fetching a branch.
    """
    from gwarchive import gitrepo

    path = make_repo(tmp_path / "tool")
    name = "x;touch$IFS/tmp/pwn"
    git(path, "branch", name)
    cfg = GitConfig(
        url="https://example.invalid",
        git="https://g/{owner}/{repo}.git?a=1&b=2",
        owner="o",
        token_cmd="true",
        timeout=5,
    )
    run = gitrepo.GitRun(cfg, None, "host", False, True)
    repo = gitrepo.Repo(path, "tool", path / ".git", False, repo="tool")
    repo.refs = [gitrepo.Ref(f"refs/heads/{name}", "unknown", "a" * 40, "b" * 40, "refused")]

    (line,) = [hint for hint in gitrepo.hint_lines(repo, run, "g push P1") if " fetch " in hint]
    url = cfg.push_url("tool")
    assert shlex.quote(url) in line
    assert shlex.quote(name) in line
    assert f" {name}" not in line, line


def test_lfs_used_does_not_read_through_a_special_gitattributes(tmp_path: Path) -> None:
    """Reading a FIFO blocks forever; a symlink to /dev/zero never ends.

    `.gitattributes` may be either, and it is a file in an archive folder that
    anything may have written, so the check has to look at the file type first.
    """
    from gwarchive import gitrepo

    path = make_repo(tmp_path / "tool")
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    (path / ".gitattributes").symlink_to(fifo)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "link")
    repo = gitrepo.Repo(path, "tool", path / ".git", False)

    result: list[bool] = []
    reader = threading.Thread(target=lambda: result.append(gitrepo._lfs_used(repo)), daemon=True)
    reader.start()
    reader.join(10)
    assert result == [False], "reading .gitattributes blocked on something that is not a file"


def test_a_config_include_fifo_is_a_repository_error_not_a_hang(tmp_path: Path) -> None:
    """A FIFO include blocks `config --list` forever, so discovery must bound it."""
    import time

    folder = tmp_path / "folder"
    repo_path = make_repo(folder / "tool")
    pipe = folder / "pipe"
    os.mkfifo(pipe)
    with (repo_path / ".git" / "config").open("a") as fh:
        fh.write(f"[include]\n\tpath = {pipe}\n")
    cfg = GitConfig(
        url="https://example.invalid",
        git="ssh://g/{owner}/{repo}.git",
        owner="o",
        token_cmd="true",
        timeout=1,
    )

    start = time.monotonic()
    (repo,) = gitrepo.discover(folder, cfg)

    assert time.monotonic() - start < 10
    assert repo.error == "reading the repository config timed out"


def test_a_plain_directory_is_not_read_as_a_copy_of_the_repository(
    archive: Path, remote: Path, server: Server
) -> None:
    """`_read_config` walks up, so a plain `app/` reported the enclosing repo.

    A repository the server records at `app` -- since moved to the folder root
    -- was refused as "this looks like a copy" of itself, because the config
    read in the unrelated plain directory found the folder's own `.git/config`.
    """
    assert run("create", "P", "Beta", "--path", archive).exit_code == 0
    folder = archive / "Project" / "P0001 Beta"
    make_repo(folder)
    code, _, err = push_json(archive, remote)
    assert code == 0, err
    server.repos["p0001"]["description"] = "gwarchive: P0001 Beta / app"
    (folder / "app").mkdir()
    (folder / "app" / "README").write_text("left behind\n")

    code, (entry,), err = push_json(archive, remote)
    assert code == 0, err
    assert "looks like a copy" not in err
    assert repos_of(entry)[0]["error"] is None


def test_a_real_copy_is_still_refused(archive: Path, remote: Path, server: Server) -> None:
    """The `.git` requirement above must not disarm the check it guards."""
    assert run("create", "P", "Beta", "--path", archive).exit_code == 0
    folder = archive / "Project" / "P0001 Beta"
    make_repo(folder)
    assert push_json(archive, remote)[0] == 0
    server.repos["p0001"]["description"] = "gwarchive: P0001 Beta / app"
    (folder / "app").mkdir()
    git(folder / "app", "init", "-q", "-b", "main")
    git(folder / "app", "config", "gwarchive.git.repo", "lab/p0001")
    # Skipped, so the stored name is not a collision in this run: what is
    # under test is what `_read_config` in it reports.
    git(folder / "app", "config", "gwarchive.git.skip", "true")

    code, (entry,), err = push_json(archive, remote)
    assert code == 1, err
    assert "looks like a copy" in err

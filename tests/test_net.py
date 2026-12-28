"""网络 op 测试：以本地 bare 仓库充当远端，覆盖 clone / fetch / pull。

sgit 不提供 push，播种远端时直接用 git。
"""

from __future__ import annotations

import pytest

from tests.conftest import git, make_bare


@pytest.fixture
def seeded_remote(sandbox, repo) -> str:
    """把已有提交的仓库推成裸仓库，作为远端。"""
    bare = make_bare(sandbox.parent / "remote.git")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-u", "origin", "main")
    return str(bare)


def test_clone_into_agent_dir(sandbox, call, seeded_remote):
    out = call("clone", url=seeded_remote, dest="agents/a1/proj")
    assert "[clone] ok" in out
    target = sandbox / "agents/a1/proj"
    assert (target / ".git").exists()
    assert "hello" in (target / "a.txt").read_text(encoding="utf-8")

    status = call("status", repo="agents/a1/proj")
    assert "分支: main" in status


def test_clone_default_dest_from_url(sandbox, call, seeded_remote):
    call("clone", url=seeded_remote)
    assert (sandbox / "remote/.git").exists()


def test_ls_remote_and_fetch(sandbox, call, seeded_remote):
    call("clone", url=seeded_remote, dest="agents/a1/proj")
    branches = call("ls_remote", repo="agents/a1/proj")
    assert "refs/heads/main" in branches
    assert "[fetch] ok" in call("fetch", repo="agents/a1/proj")


def test_pull_conflict_returns_file_list(sandbox, call, seeded_remote):
    call("clone", url=seeded_remote, dest="agents/a1/proj")
    call("clone", url=seeded_remote, dest="agents/a2/proj")
    a1 = sandbox / "agents/a1/proj"
    a2 = sandbox / "agents/a2/proj"

    # a1 在规范分支上改一行并推送（推送用 git，sgit 没有 push）
    call("switch", repo="agents/a1/proj", branch="feat/sync", start_point="main")
    (a1 / "a.txt").write_text("a1\n", encoding="utf-8")
    call("add", repo="agents/a1/proj")
    call("commit", repo="agents/a1/proj", message="feat: a1 change")
    git(a1, "push", "-u", "origin", "feat/sync")

    # a2 在同一行改动后拉取 → 冲突
    call("switch", repo="agents/a2/proj", branch="feat/sync", start_point="main")
    (a2 / "a.txt").write_text("a2\n", encoding="utf-8")
    call("add", repo="agents/a2/proj")
    call("commit", repo="agents/a2/proj", message="feat: a2 change")
    out = call("pull", repo="agents/a2/proj", branch="feat/sync")
    assert "conflict" in out or "冲突文件: 1" in out
    assert "a.txt" in out


def test_push_is_not_an_op(sandbox, call):
    out = call("push", branch="feat/x")
    assert "[error] unknown op" in out
    assert "push" not in out.split("可用 op: ")[1]

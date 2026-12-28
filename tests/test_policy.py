"""PR 规范测试：纯函数规则 + commit/switch 的硬拦截 + check 自检。"""

from __future__ import annotations

from sgit import policy
from tests.conftest import git


def test_branch_name_accepts_conventional():
    assert policy.check_branch_name("feat/add-policy", ("main",)) == []


def test_branch_name_rejects_bad_format():
    codes = [v.code for v in policy.check_branch_name("feature_x", ("main",))]
    assert "branch-format" in codes


def test_branch_name_rejects_unknown_type():
    codes = [v.code for v in policy.check_branch_name("wip/thing", ("main",))]
    assert "branch-type" in codes


def test_branch_name_rejects_reserved():
    codes = [v.code for v in policy.check_branch_name("dev", ("main",))]
    assert "branch-reserved" in codes


def test_commit_message_ok():
    assert policy.check_commit_message("feat(policy): add gate") == []


def test_commit_message_rejects_format():
    codes = [v.code for v in policy.check_commit_message("add gate")]
    assert "msg-format" in codes


def test_commit_message_rejects_vague_subject():
    codes = [v.code for v in policy.check_commit_message("fix: update")]
    assert "msg-vague" in codes


def test_commit_message_rejects_trailing_period():
    codes = [v.code for v in policy.check_commit_message("fix: handle empty args.")]
    assert "msg-period" in codes


def test_commit_message_rejects_long_subject():
    codes = [v.code for v in policy.check_commit_message("fix: " + "x" * 80)]
    assert "msg-long" in codes


def test_paths_reject_secrets():
    codes = [v.code for v in policy.check_paths(["config/.env", "deploy/id_rsa"])]
    assert codes.count("path-secret") == 2


def test_paths_allow_env_example():
    assert policy.check_paths([".env.example"]) == []


def test_paths_reject_junk_dirs():
    codes = [v.code for v in policy.check_paths(["node_modules/x/index.js"])]
    assert "path-junk" in codes


def test_paths_warn_large_file():
    violations = policy.check_paths(["big.bin"], {"big.bin": 2 * 1024 * 1024})
    assert [v.level for v in violations] == ["warn"]


def test_paths_block_huge_file():
    violations = policy.check_paths(["huge.bin"], {"huge.bin": 6 * 1024 * 1024})
    assert [v.level for v in violations] == ["block"]


def test_commit_blocked_on_protected_branch(repo, call):
    assert "[switch] ok" in call("switch", branch="main")
    (repo / "a.txt").write_text("changed on main\n", encoding="utf-8")
    call("add")
    rejected = call("commit", message="feat: should be blocked")
    assert "[commit] rejected" in rejected
    assert "branch-protected" in rejected


def test_commit_blocked_on_bad_message(repo, call):
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    call("add")
    out = call("commit", message="update")
    assert "[commit] rejected" in out
    assert "msg-format" in out


def test_commit_blocked_on_secret_file(repo, call):
    (repo / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    call("add")
    out = call("commit", message="chore: add env")
    assert "[commit] rejected" in out
    assert "path-secret" in out


def test_switch_blocked_on_bad_new_branch(repo, call):
    out = call("switch", branch="hotfix", start_point="main")
    assert "[switch] rejected" in out
    assert "branch-format" in out


def test_check_passes_on_clean_branch(repo, call):
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    call("add")
    call("commit", message="feat: add c")
    out = call("check", ref="main")
    assert "[check] ok" in out
    assert "提交: 1 个" in out


def test_check_blocks_protected_branch(repo, call):
    call("switch", branch="main")
    out = call("check")
    assert "[check] rejected" in out
    assert "branch-protected" in out


def test_check_blocks_empty_diff(repo, call):
    call("switch", branch="feat/empty", start_point="chore/work")
    out = call("check", ref="chore/work")
    assert "[check] rejected" in out
    assert "empty-diff" in out


def test_check_blocks_merge_commit(repo, call):
    call("switch", branch="feat/side", start_point="chore/work")
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    call("add")
    call("commit", message="feat: side change")

    call("switch", branch="chore/top", start_point="chore/work")
    (repo / "top.txt").write_text("top\n", encoding="utf-8")
    call("add")
    call("commit", message="chore: top change")
    assert "[merge] ok" in call("merge", ref="feat/side")

    out = call("check", ref="chore/work")
    assert "[check] rejected" in out
    assert "history-merge" in out


def test_rebase_keeps_history_linear(repo, call):
    call("switch", branch="feat/side", start_point="chore/work")
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    call("add")
    call("commit", message="feat: side change")

    call("switch", branch="chore/work")
    (repo / "a.txt").write_text("base moved\n", encoding="utf-8")
    call("add")
    call("commit", message="chore: move base")

    call("switch", branch="feat/side")
    assert "[rebase] ok" in call("rebase", ref="chore/work")
    assert git(repo, "rev-list", "--merges", "chore/work..HEAD").stdout.strip() == ""

    out = call("check", ref="chore/work")
    assert "[check] ok" in out

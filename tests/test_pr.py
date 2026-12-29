"""远端写 op 测试：推分支与 PR。

HTTP 层全部打桩，不真连 GitHub；push 用本地裸仓库当远端。
覆盖三条闸门：分支撞名探测、PR 归属记录、仓库白名单。
"""

from __future__ import annotations

import json

import pytest

from sgit import github
from sgit.ops import pr as pr_ops
from tests.conftest import git, make_bare

SLUG = "OneSleepWorm/sgit"
FAKE_TOKEN = "ghp_fake_token_for_test"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """默认清空 GitHub 相关环境，避免外部 shell 的 token 影响判定。"""
    for key in ("SGIT_REPO", "SGIT_BASE", "SGIT_GH_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def bare_remote(sandbox, repo):
    """repo 的 origin 指向本地裸仓库：push 不需要任何凭据。"""
    bare = make_bare(sandbox.parent / "remote.git")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-u", "origin", "main")
    return bare


def commit_file(repo, name: str, text: str, message: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", message)


def head_of(repo) -> str:
    return git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------- parse_remote

@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/o/r.git", ("github.com", "o", "r")),
        ("https://github.com/o/r", ("github.com", "o", "r")),
        ("git@github.com:o/r.git", ("github.com", "o", "r")),
        ("ssh://git@github.com/o/r.git", ("github.com", "o", "r")),
        ("https://user:token@github.com/o/r.git", ("github.com", "o", "r")),
        ("/tmp/remote.git", None),
        ("file:///tmp/remote.git", None),
    ],
)
def test_parse_remote(url, expected):
    assert github.parse_remote(url) == expected


# ---------------------------------------------------------------- push 闸门

def test_push_rejects_protected_branch(bare_remote, call):
    call("switch", branch="main")
    out = call("push")
    assert "rejected" in out
    assert "保留名" in out or "保护分支" in out


def test_push_requires_whitelisted_repo(repo, call):
    """GitHub 远端必须与 SGIT_REPO 一致，否则一行都不许写出去。"""
    git(repo, "remote", "add", "origin", "https://github.com/evil/repo.git")
    out = call("push")
    assert "rejected" in out
    assert "SGIT_REPO" in out


def test_push_rejects_other_repo(repo, call, monkeypatch):
    monkeypatch.setenv("SGIT_REPO", SLUG)
    git(repo, "remote", "add", "origin", "https://github.com/evil/repo.git")
    out = call("push")
    assert "rejected" in out
    assert "不在白名单" in out


def test_push_rejects_off_format_branch(repo, call, bare_remote):
    git(repo, "switch", "-c", "wip")
    out = call("push")
    assert "rejected" in out
    assert "不符合 <type>/<slug>" in out or "不能推到远端" in out


def test_push_new_branch_records_state(sandbox, bare_remote, call, repo):
    out = call("push")
    assert "[push] ok" in out
    assert "新建远端分支" in out

    remote_branches = git(bare_remote, "branch", "--list", "chore/work").stdout
    assert "chore/work" in remote_branches

    state = json.loads((sandbox / ".git" / "sgit" / "pushes.json").read_text(encoding="utf-8"))
    assert state["chore/work"]["pushed"] == head_of(repo)


def test_push_up_to_date_shortcut(bare_remote, call):
    call("push")
    out = call("push")
    assert "已是最新" in out


def test_push_detects_same_name_branch_from_other_clone(sandbox, bare_remote, call, repo):
    """两个克隆各自开了同名分支：后到的那个必须被挡住，而不是覆盖。"""
    call("switch", branch="feat/shared", start_point="main")
    commit_file(repo, "a.txt", "from a\n", "feat: change from a")
    assert "[push] ok" in call("push")

    call("clone", url=str(bare_remote), dest="b")
    other = sandbox / "b"
    git(other, "switch", "-c", "feat/shared", "origin/main")
    commit_file(other, "a.txt", "from b\n", "feat: change from b")

    out = call("push", repo="b")
    assert "rejected" in out
    assert "你本地没有的提交" in out

    forced = call("push", repo="b", force=True)
    assert "rejected" in forced
    assert "已被别人改写" in forced

    # 远端仍是 a 的提交
    assert git(bare_remote, "rev-parse", "refs/heads/feat/shared").stdout.strip() != head_of(other)


def test_push_force_allowed_for_own_branch_after_rebase(bare_remote, call, repo):
    call("switch", branch="feat/solo", start_point="main")
    commit_file(repo, "a.txt", "v1\n", "feat: first take")
    assert "[push] ok" in call("push")

    git(repo, "commit", "--amend", "-m", "feat: second take")
    rewritten = head_of(repo)

    blocked = call("push")
    assert "rejected" in blocked

    allowed = call("push", force=True)
    assert "[push] ok" in allowed
    assert "强推" in allowed
    assert git(bare_remote, "rev-parse", "refs/heads/feat/solo").stdout.strip() == rewritten


# ---------------------------------------------------------------- PR 闸门

@pytest.fixture
def gh_ready(repo, call, monkeypatch):
    """origin 指向白名单仓库，远端探测改用本地 HEAD，HTTP 层由各用例打桩。"""
    git(repo, "remote", "add", "origin", f"https://github.com/{SLUG}.git")
    call("switch", branch="feat/pr-flow", start_point="main")
    commit_file(repo, "b.txt", "pr\n", "feat: prepare pr")
    monkeypatch.setenv("SGIT_REPO", SLUG)
    monkeypatch.setenv("SGIT_GH_TOKEN", FAKE_TOKEN)
    monkeypatch.setattr(pr_ops, "_remote_head", lambda cfg, p, path, branch: head_of(path))
    return repo


def fake_api(monkeypatch, table):
    calls = []

    def _call(cfg, method, path, payload=None):
        calls.append((method, path, payload))
        for (want_method, prefix), value in table:
            if method != want_method:
                continue
            if "?" in prefix:
                if path.startswith(prefix):
                    return value
            elif path.split("?")[0] == prefix:
                return value
        if method == "GET" and "/comments" in path:
            return []
        raise AssertionError(f"未预期的请求: {method} {path}")

    monkeypatch.setattr(github, "call", _call)
    return calls


def pr_payload(number=7, **overrides):
    data = {
        "number": number,
        "state": "open",
        "merged": False,
        "draft": False,
        "mergeable": True,
        "mergeable_state": "clean",
        "title": "feat: prepare pr",
        "html_url": f"https://github.com/{SLUG}/pull/{number}",
        "head": {"ref": "feat/pr-flow", "repo": {"full_name": SLUG}},
        "base": {"ref": "main"},
        "review_comments": 0,
    }
    data.update(overrides)
    return data


def test_pr_requires_token(gh_ready, call, monkeypatch):
    monkeypatch.delenv("SGIT_GH_TOKEN", raising=False)
    out = call("pr_status")
    assert "no-token" in out
    assert "SGIT_GH_TOKEN" in out


def test_pr_create_requires_config(gh_ready, call, monkeypatch):
    monkeypatch.delenv("SGIT_GH_TOKEN", raising=False)
    monkeypatch.delenv("SGIT_REPO", raising=False)
    out = call("pr_create", title="feat: prepare pr")
    assert "rejected" in out
    assert "SGIT_REPO" in out


def test_pr_create_requires_pushed_branch(gh_ready, call, monkeypatch):
    monkeypatch.setattr(pr_ops, "_remote_head", lambda cfg, p, path, branch: None)
    out = call("pr_create", title="feat: prepare pr")
    assert "rejected" in out
    assert "先 op=push" in out


def test_pr_create_rejects_bad_title(gh_ready, call):
    out = call("pr_create", title="update")
    assert "rejected" in out
    assert "提交规范" in out


def test_pr_create_rejects_non_protected_base(gh_ready, call, monkeypatch):
    monkeypatch.setenv("SGIT_BASE", "release")
    out = call("pr_create", title="feat: prepare pr")
    assert "rejected" in out
    assert "不是保护分支" in out


def test_pr_create_posts_and_is_idempotent(sandbox, gh_ready, call, monkeypatch):
    calls = fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls?state=open"), []),
            (("POST", f"/repos/{SLUG}/pulls"), pr_payload()),
        ],
    )
    out = call("pr_create", title="feat: prepare pr", body="细节")
    assert "[pr_create] ok" in out
    assert "PR #7" in out
    assert calls[-1][2]["base"] == "main"
    assert calls[-1][2]["head"] == "feat/pr-flow"

    state = json.loads((sandbox / ".git" / "sgit" / "pushes.json").read_text(encoding="utf-8"))
    assert state["feat/pr-flow"]["pr"] == 7

    fake_api(monkeypatch, [(("GET", f"/repos/{SLUG}/pulls?state=open"), [pr_payload()])])
    again = call("pr_create", title="feat: prepare pr")
    assert "没有重复创建" in again


def test_pr_status_uses_recorded_number(gh_ready, call, monkeypatch):
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls?state=open"), []),
            (("POST", f"/repos/{SLUG}/pulls"), pr_payload()),
        ],
    )
    call("pr_create", title="feat: prepare pr")

    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/7/reviews"), [{"state": "CHANGES_REQUESTED", "user": {"login": "alice"}, "body": "请补测试"}]),
            (("GET", f"/repos/{SLUG}/pulls/7"), pr_payload()),
        ],
    )
    out = call("pr_status")
    assert "[pr_status] ok" in out
    assert "PR #7 · open" in out
    assert "CHANGES_REQUESTED @alice" in out
    assert "等人工审批" in out


def test_pr_status_falls_back_to_head_query(gh_ready, call, monkeypatch):
    calls = fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls?state=all"), [pr_payload(9)]),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
        ],
    )
    out = call("pr_status")
    assert "PR #9" in out
    assert calls[0][1].endswith("state=all&head=OneSleepWorm%3Afeat%2Fpr-flow")


def test_pr_status_reports_merged(gh_ready, call, monkeypatch):
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls?state=all"), [pr_payload(9, state="closed", merged=True)]),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
        ],
    )
    out = call("pr_status")
    assert "merged" in out
    assert "已合并" in out


def test_pr_status_ignores_foreign_number(gh_ready, call, monkeypatch, sandbox):
    """本地记录的号若属于别的分支，必须回落到 head 查询，不能张冠李戴。"""
    state_dir = sandbox / ".git" / "sgit"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "pushes.json").write_text(
        json.dumps({"feat/pr-flow": {"pr": 3, "pushed": ""}}), encoding="utf-8"
    )
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/3"), pr_payload(3, head={"ref": "feat/other"})),
            (("GET", f"/repos/{SLUG}/pulls?state=all"), [pr_payload(9)]),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
        ],
    )
    out = call("pr_status")
    assert "PR #9" in out


def test_push_branch_param_uses_that_branch_tip(sandbox, bare_remote, call, repo):
    """传 branch= 推非当前分支时，记录的 tip 必须是那个分支的，不是 HEAD 的。"""
    git(repo, "switch", "-c", "feat/other", "main")
    commit_file(repo, "other.txt", "other\n", "feat: other branch")
    other_tip = head_of(repo)
    git(repo, "switch", "chore/work")
    assert head_of(repo) != other_tip

    out = call("push", branch="feat/other")
    assert "[push] ok" in out
    assert git(bare_remote, "rev-parse", "refs/heads/feat/other").stdout.strip() == other_tip
    state = json.loads((sandbox / ".git" / "sgit" / "pushes.json").read_text(encoding="utf-8"))
    assert state["feat/other"]["pushed"] == other_tip


def test_pr_status_reports_failed_checks(gh_ready, call, monkeypatch):
    fake_api(
        monkeypatch,
        [
            (
                ("GET", f"/repos/{SLUG}/pulls?state=all"),
                [pr_payload(9, head={"ref": "feat/pr-flow", "sha": "abc123"})],
            ),
            (
                ("GET", f"/repos/{SLUG}/commits/abc123/check-runs"),
                {
                    "check_runs": [
                        {"name": "ci", "status": "completed", "conclusion": "failure", "html_url": "https://x/1"},
                        {"name": "lint", "status": "completed", "conclusion": "success"},
                    ]
                },
            ),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
        ],
    )
    out = call("pr_status")
    assert "CI: 共 2 项，失败 1" in out
    assert "失败: ci" in out


def test_pr_status_counts_checks_beyond_first_page(gh_ready, call, monkeypatch):
    """检查超过 100 项时必须翻页，失败项不能被第一页的成功淹没。"""
    ok = {"name": "ci", "status": "completed", "conclusion": "success"}
    fake_api(
        monkeypatch,
        [
            (
                ("GET", f"/repos/{SLUG}/pulls?state=all"),
                [pr_payload(9, head={"ref": "feat/pr-flow", "sha": "abc123"})],
            ),
            (
                ("GET", f"/repos/{SLUG}/commits/abc123/check-runs?per_page=100&page=2"),
                {"total_count": 101, "check_runs": [{"name": "late", "status": "completed", "conclusion": "failure"}]},
            ),
            (
                ("GET", f"/repos/{SLUG}/commits/abc123/check-runs?per_page=100&page=1"),
                {"total_count": 101, "check_runs": [dict(ok) for _ in range(100)]},
            ),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
        ],
    )
    out = call("pr_status")
    assert "CI: 共 101 项，失败 1" in out
    assert "失败: late" in out


def test_github_call_translates_body_read_timeout(monkeypatch):
    """响应正文卡住抛的裸 TimeoutError 必须翻译成 GithubError，而不是崩掉 op。"""
    from sgit.config import load_config

    monkeypatch.setenv("SGIT_GH_TOKEN", FAKE_TOKEN)

    class Stalled:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            raise TimeoutError("stalled")

    monkeypatch.setattr(github.urllib.request, "urlopen", lambda *a, **k: Stalled())
    with pytest.raises(github.GithubError) as caught:
        github.call(load_config(), "GET", "/repos/o/r")
    assert caught.value.kind == "network"


def test_pr_status_by_number_shows_inline_comments(gh_ready, call, monkeypatch):
    """传 number 时按编号查，不依赖当前分支；行内评论要能看到文件与行号。"""
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/9/comments"), [
                {"user": {"login": "coderabbitai[bot]"}, "path": "src/sgit/ops/pr.py",
                 "line": 240, "body": "Handle pagination before reporting totals."},
            ]),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
            (("GET", f"/repos/{SLUG}/pulls/9"), pr_payload(9)),
        ],
    )
    call("switch", branch="main")
    out = call("pr_status", number=9)
    assert "PR #9" in out
    assert "行内评论: 共 1 条" in out
    assert "src/sgit/ops/pr.py:240" in out
    assert "pagination" in out


def test_pr_status_rejects_invalid_number(gh_ready, call, monkeypatch):
    fake_api(monkeypatch, [])
    out = call("pr_status", number=0)
    assert "rejected" in out
    assert "编号" in out


def test_pr_status_inline_comment_strips_html(gh_ready, call, monkeypatch):
    """审查 AI 的评论以 HTML 标记开头时，摘要必须先剥标记再截断。"""
    body = "<!-- " + "x" * 300 + " --><details><summary>Minor</summary></details> 真正的意见在这里"
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/9/comments"), [
                {"user": {"login": "coderabbitai[bot]"}, "path": "a.py", "line": 1, "body": body},
            ]),
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
            (("GET", f"/repos/{SLUG}/pulls/9"), pr_payload(9)),
        ],
    )
    out = call("pr_status", number=9)
    assert "<!--" not in out
    assert "<details>" not in out
    assert "真正的意见在这里" in out


def test_pr_status_rejects_bool_number(gh_ready, call, monkeypatch):
    fake_api(monkeypatch, [])
    out = call("pr_status", number=True)
    assert "rejected" in out


def test_pr_status_foreign_pr_next_steps_readonly(gh_ready, call, monkeypatch):
    """按编号查别人的 PR 时，下一步不能误导本地写操作。"""
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
            (("GET", f"/repos/{SLUG}/pulls/9"), pr_payload(9, head={"ref": "feat/other"})),
        ],
    )
    out = call("pr_status", number=9)
    assert "仅供查看" in out
    assert "op=push" not in out


def test_excerpt_preserves_code_spans():
    from sgit.ops.pr import _excerpt

    assert _excerpt("比较 `a < b > c` 与 <b>粗体</b>") == "比较 `a < b > c` 与 粗体"
    assert _excerpt("<!-- `" + "x" * 230 + " --> Actual finding: fix `handler`.") == (
        "Actual finding: fix `handler`."
    )


def test_pr_status_deleted_fork_repo_is_foreign(gh_ready, call, monkeypatch):
    """fork 源仓库被删时 head.repo 为 null，不能因此放宽归属判断。"""
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
            (("GET", f"/repos/{SLUG}/pulls/9"),
             pr_payload(9, head={"ref": "feat/pr-flow", "repo": None})),
        ],
    )
    out = call("pr_status", number=9)
    assert "仅供查看" in out


def test_mcp_number_rejects_bool():
    """MCP 参数校验层必须拒绝 number=True，不能强转成 PR #1。"""
    import asyncio

    from sgit.server import mcp

    with pytest.raises(Exception, match="."):
        asyncio.run(
            mcp._tool_manager.call_tool("sgit", {"op": "pr_status", "number": True}, None)
        )


def test_pr_status_same_repo_other_branch_readonly(gh_ready, call, monkeypatch):
    """同仓库但分支不同，同样是跨分支只读查看。"""
    fake_api(
        monkeypatch,
        [
            (("GET", f"/repos/{SLUG}/pulls/9/reviews"), []),
            (("GET", f"/repos/{SLUG}/pulls/9"),
             pr_payload(9, head={"ref": "feat/other", "repo": {"full_name": SLUG}})),
        ],
    )
    out = call("pr_status", number=9)
    assert "仅供查看" in out
    assert "op=push" not in out

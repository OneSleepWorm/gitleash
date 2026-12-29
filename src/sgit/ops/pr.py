"""远端写操作：推分支、开 PR、查 PR 状态。

这是 sgit 唯一的对外写入口，所以三处各设一道闸门，对应三种串味风险：

1. 分支撞名：推之前先 ls-remote 探测远端 tip。远端 tip 不是本地祖先，说明这个
   同名分支里躺着别人的提交，直接拒绝；只有「本地记录里最后一次推送的 tip」等于
   远端 tip 时，才允许 --force-with-lease 改写自己那条分支。
2. 请求归属：PR 号绑在分支上，记进 .git/sgit/pushes.json（每个克隆一份，不串）。
   不传 number 时按分支归属查询；显式传 number 为跨分支只读查询，不给本地写操作建议。
3. 权限外溢：远端必须是 SGIT_REPO 白名单里的 github.com 仓库，token 只从环境读，
   只打这一个仓库。合并权在人，这里没有 merge / approve。
"""

from __future__ import annotations

import json
import re
import urllib.parse
from pathlib import Path
from typing import Any

from .. import github, policy
from ..config import Config
from ..errors import diagnose
from ..format import render
from ..repo import current_branch, resolve_path
from ..runner import run_git

_UNKNOWN = "?"


class Refused(Exception):
    """可预期的拒绝：不是程序出错，原样回给调用方。"""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def _reject(op: str, refused: Refused) -> str:
    lines = [f"[{op}] rejected · {refused.message}"]
    if refused.hint:
        lines.append(f"  hint: {refused.hint}")
    return "\n".join(lines)


def _gh_error(op: str, exc: github.GithubError) -> str:
    lines = [f"[{op}] {exc.kind} · {exc.message}"]
    if exc.hint:
        lines.append(f"  hint: {exc.hint}")
    return "\n".join(lines)


def _ok(op: str, body: str, repo: Path) -> str:
    return f"[{op}] ok · repo={repo}\n{body.rstrip()}"


# ---------------------------------------------------------------- 本地状态

def _state_path(cfg: Config, repo: Path) -> Path:
    probe = run_git(cfg, "git_dir", ["rev-parse", "--absolute-git-dir"], repo=repo, read_only=True)
    base = Path(probe.stdout.strip()) if probe.exit_code == 0 and probe.stdout.strip() else repo / ".git"
    return base / "sgit" / "pushes.json"


def _load(cfg: Config, repo: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(cfg, repo).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(cfg: Config, repo: Path, state: dict[str, Any]) -> None:
    path = _state_path(cfg, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _record(state: dict[str, Any], branch: str) -> dict[str, Any]:
    item = state.get(branch)
    return item if isinstance(item, dict) else {}


def _remember(cfg: Config, repo: Path, branch: str, *, pushed: str, pr: Any = None) -> None:
    state = _load(cfg, repo)
    item = _record(state, branch)
    item["pushed"] = pushed
    if pr is not None:
        item["pr"] = pr
    state[branch] = item
    _save(cfg, repo, state)


# ---------------------------------------------------------------- 前置校验

def _work_branch(cfg: Config, p, repo: Path) -> str:
    name = p.branch or current_branch(cfg, repo)
    if not name:
        raise Refused("当前是 detached HEAD，无法确定要操作的分支。", "传 branch=...，或先 op=switch 到工作分支。")
    return name


def _usable_branch(cfg: Config, branch: str) -> None:
    """能推到远端的分支必须已经在 PR 规范里：非保护名、<type>/<slug>。"""
    blocked = policy.blocked(policy.check_branch_name(branch, cfg.protected))
    if blocked:
        detail = "；".join(item.message for item in blocked)
        raise Refused(f"分支 {branch!r} 不能推到远端：{detail}", blocked[0].fix)


def _remote_url(cfg: Config, p, repo: Path) -> str:
    probe = run_git(cfg, "remote", ["remote", "get-url", p.remote], repo=repo, read_only=True)
    if probe.exit_code != 0:
        raise Refused(
            f"仓库没有远端 {p.remote!r}。",
            "先 op=remote_add url=<...>，或改用 remote=... 指定已有远端。",
        )
    return probe.stdout.strip()


def _guard(cfg: Config, p, repo: Path, *, allow_local: bool) -> tuple[str | None, str | None]:
    """白名单闸门：远端必须是 SGIT_REPO 指定的 github.com 仓库。

    本地路径远端没有对外凭据，allow_local=True 时放行（推本地裸仓库是常规动作）。
    """
    url = _remote_url(cfg, p, repo)
    parsed = github.parse_remote(url)
    if parsed is None:
        if allow_local:
            return None, None
        raise Refused(
            f"远端 {url} 不是 GitHub 地址，无法开 PR。",
            "把 origin 指向 https://github.com/<owner>/<repo>.git。",
        )

    host, owner, name = parsed
    slug = f"{owner}/{name}"
    if host != "github.com":
        raise Refused(f"远端主机 {host} 不在支持范围内。", "sgit 的远端写操作只对接 github.com。")
    if not cfg.repo_slug:
        raise Refused(
            f"远端属于 {slug}，但未配置 SGIT_REPO，远端写操作默认关闭。",
            "让操作者在 MCP 配置里设置 SGIT_REPO=owner/repo（fine-grained PAT 也要只授权这一个仓库）。",
        )
    if slug.lower() != cfg.repo_slug.lower():
        raise Refused(
            f"远端 {slug} 不在白名单 {cfg.repo_slug} 内，拒绝写入。",
            "本进程只能写白名单里的仓库；换地址要由操作者改配置。",
        )
    return slug, owner


def _guard_base(cfg: Config) -> None:
    if cfg.base not in cfg.protected:
        raise Refused(
            f"PR 目标分支 {cfg.base!r} 不是保护分支。",
            f"base 只能是 {', '.join(cfg.protected)} 之一，用 SGIT_BASE 指定。",
        )


def _branch_sha(cfg: Config, repo: Path, branch: str) -> str:
    """目标分支自己的 tip。branch 参数可以不是当前分支，不能拿 HEAD 代替。"""
    probe = run_git(
        cfg, "rev_parse", ["rev-parse", "--verify", f"refs/heads/{branch}"], repo=repo, read_only=True
    )
    if probe.exit_code != 0:
        raise Refused(f"本地没有分支 {branch!r}，或它还没有任何提交。", "先 op=switch 建分支、op=commit 再推。")
    return probe.stdout.strip()


def _remote_head(cfg: Config, p, repo: Path, branch: str) -> str | None:
    """远端同名分支的 tip；不存在返回 None。这是分支撞名的唯一判据。"""
    result = run_git(cfg, "push", ["ls-remote", "--heads", p.remote, f"refs/heads/{branch}"], repo=repo)
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise Refused(
            f"探测远端分支失败：{detail[-1] if detail else '未知错误'}",
            "确认远端可达、凭据可用；可用 op=ls_remote 单独验证。",
        )
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.strip() == f"refs/heads/{branch}":
            return sha.strip()
    return None


def _is_ancestor(cfg: Config, repo: Path, ancestor: str, descendant: str) -> bool:
    probe = run_git(
        cfg, "merge-base", ["merge-base", "--is-ancestor", ancestor, descendant], repo=repo, read_only=True
    )
    return probe.exit_code == 0


# ---------------------------------------------------------------- 渲染

def _summary(pr: dict[str, Any]) -> str:
    head = (pr.get("head") or {}).get("ref", _UNKNOWN)
    base = (pr.get("base") or {}).get("ref", _UNKNOWN)
    merged = " · merged" if pr.get("merged") else ""
    lines = [f"PR #{pr.get('number')} · {pr.get('state')}{merged} · {head} → {base}"]
    if pr.get("title"):
        lines.append(f"  title: {pr['title']}")
    if pr.get("state") == "open":
        lines.append(
            f"  mergeable: {pr.get('mergeable')}（{pr.get('mergeable_state')}）"
            f" · draft: {bool(pr.get('draft'))}"
            f" · 评审意见: {pr.get('review_comments', 0)} 条"
        )
    if pr.get("html_url"):
        lines.append(f"  URL: {pr['html_url']}")
    return "\n".join(lines)


def _excerpt(body: Any, limit: int = 200) -> str:
    """评论摘要：先剥掉 HTML 注释与标签再截断。

    审查 AI 的评论正文常以一大段 HTML 标记开头，直接截断前 200 字
    截到的全是标记，真正的意见反而看不见。
    """
    text = body if isinstance(body, str) else ""
    # 先删 HTML 注释再保护代码段：注释里若有奇数个反引号，
    # 会和正文反引号配对，把整段注释当代码段保护起来。
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    spans: list[str] = []

    def _keep(match: re.Match[str]) -> str:
        spans.append(match.group(1))
        return f"\x00{len(spans) - 1}\x00"

    text = re.sub(r"`([^`]+)`", _keep, text)
    text = re.sub(r"<[^>]+>", " ", text)
    for index, span in enumerate(spans):
        text = text.replace(f"\x00{index}\x00", f"`{span}`")
    return " ".join(text.split())[:limit] or "(无正文)"


def _paged(cfg: Config, path: str) -> list[Any]:
    """翻完所有页再计数：只读第一页会把总数和「最近几条」都报错。"""
    items: list[Any] = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        batch = github.call(cfg, "GET", f"{path}{sep}per_page=100&page={page}")
        if not isinstance(batch, list) or not batch:
            break
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def _feedback(cfg: Config, slug: str, number: Any) -> list[str]:
    """最近几条 review 摘要：被打回时至少要能看到理由。"""
    if not isinstance(number, int):
        return []
    try:
        reviews = _paged(cfg, f"{github.repo_path(slug)}/pulls/{number}/reviews")
    except github.GithubError as exc:
        return [f"  评审: 读不到（{exc.kind}）", *_inline_comments(cfg, slug, number)]
    if not isinstance(reviews, list) or not reviews:
        return ["  评审: 还没有 review", *_inline_comments(cfg, slug, number)]

    lines = [f"  评审: 共 {len(reviews)} 条，最近 {min(3, len(reviews))} 条"]
    for review in reviews[-3:]:
        author = (review.get("user") or {}).get("login", _UNKNOWN)
        text = _excerpt(review.get("body"))
        lines.append(f"    - {review.get('state', _UNKNOWN)} @{author}: {text}")
    lines += _inline_comments(cfg, slug, number)
    return lines


def _inline_comments(cfg: Config, slug: str, number: int) -> list[str]:
    """行内评论：审查 AI 的具体发现都在这里，被打回时要能看到哪一行有什么问题。"""
    try:
        comments = _paged(cfg, f"{github.repo_path(slug)}/pulls/{number}/comments")
    except github.GithubError as exc:
        return [f"  行内评论: 读不到（{exc.kind}）"]
    if not isinstance(comments, list) or not comments:
        return ["  行内评论: 无"]
    lines = [f"  行内评论: 共 {len(comments)} 条，最近 {min(5, len(comments))} 条"]
    for comment in comments[-5:]:
        author = (comment.get("user") or {}).get("login", _UNKNOWN)
        path = comment.get("path", _UNKNOWN)
        line = comment.get("line") or comment.get("original_line") or _UNKNOWN
        text = _excerpt(comment.get("body"))
        lines.append(f"    - {path}:{line} @{author}: {text}")
    return lines


def _checks(cfg: Config, slug: str, pr: dict[str, Any], *, own: bool = True) -> list[str]:
    """head 提交的 CI 检查结果：被 CI 打回时，agent 要能看到是哪一项红了。"""
    sha = (pr.get("head") or {}).get("sha")
    if pr.get("state") != "open" or not isinstance(sha, str) or not sha:
        return []
    runs: list[dict[str, Any]] = []
    try:
        page = 1
        while True:
            data = github.call(
                cfg, "GET", f"{github.repo_path(slug)}/commits/{sha}/check-runs?per_page=100&page={page}"
            )
            batch = data.get("check_runs") if isinstance(data, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            runs.extend(batch)
            total = data.get("total_count") if isinstance(data, dict) else None
            if not isinstance(total, int) or len(runs) >= total:
                break
            page += 1
    except github.GithubError as exc:
        return [f"  CI: 读不到（{exc.kind}）"]
    if not runs:
        return ["  CI: 还没有检查结果"]

    failed = [r for r in runs if r.get("conclusion") in {"failure", "timed_out", "cancelled", "action_required"}]
    running = [r for r in runs if r.get("status") != "completed"]
    lines = [f"  CI: 共 {len(runs)} 项，失败 {len(failed)}，进行中 {len(running)}"]
    for run in failed:
        lines.append(f"    - 失败: {run.get('name', _UNKNOWN)}（{run.get('conclusion')}）{run.get('html_url', '')}".rstrip())
    if failed and own:
        lines.append("  下一步: 修好失败的检查，commit 后 op=push 更新这个 PR。")
    elif failed:
        head_ref = (pr.get("head") or {}).get("ref", _UNKNOWN)
        lines.append(f"  下一步: 失败项需在该 PR 的分支（{head_ref}）上处理，当前为跨分支只读查看。")
    return lines


def _next_steps(pr: dict[str, Any], *, own: bool = True) -> list[str]:
    if not own:
        head_ref = (pr.get("head") or {}).get("ref", _UNKNOWN)
        return [f"下一步: 这不是当前分支的 PR（head={head_ref}），仅供查看；本地写操作请先切到对应分支。"]
    if pr.get("merged"):
        return ["下一步: 已合并。可 op=branch_delete 清理本地分支，op=pull 同步 base。"]
    if pr.get("state") == "closed":
        return ["下一步: PR 已关闭且未合并（被打回）。改完 push 后 op=pr_create 重开一个。"]
    steps = ["下一步: open，等人工审批。sgit 没有 approve / merge 能力。"]
    if pr.get("mergeable_state") == "dirty":
        base_ref = (pr.get("base") or {}).get("ref", _UNKNOWN)
        steps.append(f"  有冲突: op=rebase ref=origin/{base_ref} 解决后 op=push force=true。")
    if pr.get("draft"):
        steps.append("  当前是 draft，需要人在网页上标记 ready for review。")
    return steps


# ---------------------------------------------------------------- op

def push(p, cfg: Config) -> str:
    repo = resolve_path(cfg, p.repo)
    try:
        branch = _work_branch(cfg, p, repo)
        _usable_branch(cfg, branch)
        _guard(cfg, p, repo, allow_local=True)

        local = _branch_sha(cfg, repo, branch)
        remote_sha = _remote_head(cfg, p, repo, branch)
        last = _record(_load(cfg, repo), branch)

        force = False
        if remote_sha is None:
            action = "新建远端分支"
        elif remote_sha == local:
            return _ok(
                "push",
                f"分支: {branch}\n远端: {p.remote}/{branch} 已是最新（{local[:7]}）\n下一步: op=pr_create",
                repo,
            )
        elif _is_ancestor(cfg, repo, remote_sha, local):
            action = "快进"
        else:
            if not p.force:
                raise Refused(
                    f"远端 {p.remote}/{branch} 上有你本地没有的提交（远端 {remote_sha[:7]}），可能是另一个会话的同名分支。",
                    "换一个 slug 重新开分支，或先 op=rebase 到远端 tip；确认是自己那条分支再 push force=true。",
                )
            if last.get("pushed") != remote_sha:
                seen = str(last.get("pushed"))[:7] if last.get("pushed") else "无"
                raise Refused(
                    f"远端 {p.remote}/{branch} 已被别人改写（远端 {remote_sha[:7]}，本地记录 {seen}）。",
                    "强推会覆盖对方的提交，已拒绝。换 slug 开新分支，或先 op=rebase 到远端 tip。",
                )
            force = True
            action = "强推（--force-with-lease）"

        args = ["push", "-u"]
        if force:
            args.append(f"--force-with-lease=refs/heads/{branch}:{remote_sha}")
        args += [p.remote, branch]

        result = run_git(cfg, "push", args, repo=repo)
        body = f"分支: {branch}\n远端: {p.remote}/{branch} · {action} · {local[:7]}"
        if result.exit_code == 0:
            _remember(cfg, repo, branch, pushed=local)
            body += '\n下一步: op=pr_create title="..."'
        return render(result, diagnose(result), body, repo=str(repo))
    except Refused as exc:
        return _reject("push", exc)


def pr_create(p, cfg: Config) -> str:
    repo = resolve_path(cfg, p.repo)
    try:
        branch = _work_branch(cfg, p, repo)
        _usable_branch(cfg, branch)
        slug, owner = _guard(cfg, p, repo, allow_local=False)
        assert slug and owner  # allow_local=False 时必须有 GitHub 仓库
        _guard_base(cfg)
        title = _pr_title(p)

        local = _branch_sha(cfg, repo, branch)
        remote_sha = _remote_head(cfg, p, repo, branch)
        if remote_sha is None:
            raise Refused(f"远端还没有 {branch} 分支。", "先 op=push 把分支推上去。")
        if remote_sha != local:
            raise Refused(
                f"远端 {branch} 在 {remote_sha[:7]}，本地 {branch} 在 {local[:7]}，内容不一致。",
                "先 op=push（确认只改自己分支时可 force=true）再开 PR。",
            )

        base = github.repo_path(slug)
        head_query = urllib.parse.quote(f"{owner}:{branch}", safe="")
        existing = github.call(cfg, "GET", f"{base}/pulls?state=open&head={head_query}")
        if isinstance(existing, list) and existing:
            number = existing[0].get("number")
            _remember(cfg, repo, branch, pushed=local, pr=number)
            return _ok(
                "pr_create",
                f"已存在未关闭的 PR #{number}，没有重复创建。\n{_summary(existing[0])}",
                repo,
            )

        created = github.call(
            cfg,
            "POST",
            f"{base}/pulls",
            {"title": title, "head": branch, "base": cfg.base, "body": p.body or ""},
        )
        if not isinstance(created, dict) or not isinstance(created.get("number"), int):
            raise Refused("GitHub 没有返回 PR 编号。", "用 op=pr_status 确认是否已创建。")

        number = created["number"]
        _remember(cfg, repo, branch, pushed=local, pr=number)
        return _ok("pr_create", f"{_summary(created)}\n下一步: 等人工审批；sgit 不提供 merge / approve。", repo)
    except Refused as exc:
        return _reject("pr_create", exc)
    except github.GithubError as exc:
        return _gh_error("pr_create", exc)


def pr_status(p, cfg: Config) -> str:
    repo = resolve_path(cfg, p.repo)
    try:
        slug, owner = _guard(cfg, p, repo, allow_local=False)
        assert slug and owner
        if p.number is not None:
            if type(p.number) is not int or p.number <= 0:
                raise Refused(f"PR 编号 {p.number!r} 无效。", "number 传正整数，如 number=4；或不传，查当前分支的 PR。")
            try:
                pr = github.call(cfg, "GET", f"{github.repo_path(slug)}/pulls/{p.number}")
            except github.GithubError as exc:
                if exc.kind == "not-found":
                    raise Refused(
                        f"没有找到 PR #{p.number}（{slug}）。",
                        "确认编号无误，或不传 number 查当前分支的 PR。",
                    ) from exc
                raise
            if not isinstance(pr, dict) or pr.get("number") != p.number:
                raise Refused(f"没有找到 PR #{p.number}。", "确认编号无误，或不传 number 查当前分支的 PR。")
        else:
            branch = _work_branch(cfg, p, repo)
            pr = _find_pr(cfg, repo, slug, owner, branch)
            if pr is None:
                raise Refused(f"没有找到 {branch} 的 PR。", "先 op=push 再 op=pr_create，或传 number 按编号查。")
        head = pr.get("head") or {}
        head_repo = (head.get("repo") or {}).get("full_name") or ""
        own = (
            head.get("ref") is not None
            and head.get("ref") == current_branch(cfg, repo)
            and head_repo.lower() == slug.lower()
        )
        lines = [
            _summary(pr),
            *_checks(cfg, slug, pr, own=own),
            *_feedback(cfg, slug, pr.get("number")),
            *_next_steps(pr, own=own),
        ]
        return _ok("pr_status", "\n".join(lines), repo)
    except Refused as exc:
        return _reject("pr_status", exc)
    except github.GithubError as exc:
        return _gh_error("pr_status", exc)


def _pr_title(p) -> str:
    """PR 标题会被 squash 成 main 上的提交，所以按提交规范校验。"""
    title = (p.title or "").strip()
    if not title and p.message:
        title = p.message.strip().splitlines()[0].strip()
    if not title:
        raise Refused("op=pr_create 需要 title（PR 标题）。", 'title="feat: ..."，或复用 message= 的首行。')
    blocked = policy.blocked(policy.check_commit_message(title))
    if blocked:
        detail = "；".join(item.message for item in blocked)
        raise Refused(f"PR 标题不符合提交规范：{detail}", blocked[0].fix)
    return title


def _find_pr(cfg: Config, repo: Path, slug: str, owner: str, branch: str) -> dict[str, Any] | None:
    """先按本地记录的 PR 号取，号不属于这个分支才回落到 head 查询。"""
    number = _record(_load(cfg, repo), branch).get("pr")
    if isinstance(number, int):
        try:
            pr = github.call(cfg, "GET", f"{github.repo_path(slug)}/pulls/{number}")
        except github.GithubError as exc:
            if exc.kind != "not-found":
                raise
        else:
            if isinstance(pr, dict) and (pr.get("head") or {}).get("ref") == branch:
                return pr

    head_query = urllib.parse.quote(f"{owner}:{branch}", safe="")
    items = github.call(cfg, "GET", f"{github.repo_path(slug)}/pulls?state=all&head={head_query}")
    if not isinstance(items, list) or not items:
        return None
    opened = [item for item in items if item.get("state") == "open"]
    return (opened or items)[0]

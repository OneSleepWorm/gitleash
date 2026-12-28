"""本地只读操作。"""

from __future__ import annotations

from .. import policy
from ..config import Config
from ..errors import Diagnosis, diagnose
from ..format import parse_status, render, render_status
from ..repo import current_branch, head_exists, ref_exists, resolve_path
from ..runner import run_git

EMPTY_REPO_HINT = "空仓库：尚无任何提交；先 add + commit。"


def _is_unborn(cfg: Config, repo) -> bool:
    """当前仓库是否还没有任何提交（HEAD 未指向任何提交）。"""
    probe = run_git(cfg, "rev_parse", ["rev-parse", "--verify", "HEAD"], repo=repo, read_only=True)
    return probe.exit_code != 0


def _finish(cfg: Config, op: str, args: list[str], *, repo, body=None) -> str:
    result = run_git(cfg, op, args, repo=repo, read_only=True)
    if body is None and result.exit_code != 0 and _is_unborn(cfg, repo):
        return render(result, Diagnosis(kind="info"), EMPTY_REPO_HINT)
    return render(result, diagnose(result), body)


def status(p, cfg: Config) -> str:
    path = resolve_path(cfg, p.repo)
    result = run_git(cfg, "status", ["status", "--porcelain=v2", "--branch"], repo=path, read_only=True)
    if result.exit_code != 0:
        return render(result, diagnose(result))
    return render(result, diagnose(result), render_status(parse_status(result.stdout)))


def diff(p, cfg: Config) -> str:
    args = ["diff"]
    if p.staged:
        args.append("--cached")
    if p.stat:
        args.append("--stat")
    if p.ref:
        args.append(p.ref)
    if p.paths:
        args += ["--", *p.paths]
    return _finish(cfg, "diff", args, repo=resolve_path(cfg, p.repo))


def log(p, cfg: Config) -> str:
    args = ["log", f"-n{p.limit}", "--date=short", "--pretty=format:%h %ad %an%d %s"]
    if p.stat:
        args.append("--stat")
    if p.ref:
        args.append(p.ref)
    if p.paths:
        args += ["--", *p.paths]
    return _finish(cfg, "log", args, repo=resolve_path(cfg, p.repo))


def show(p, cfg: Config) -> str:
    args = ["show"]
    if p.stat:
        args.append("--stat")
    args.append(p.ref or "HEAD")
    return _finish(cfg, "show", args, repo=resolve_path(cfg, p.repo))


def blame(p, cfg: Config) -> str:
    if not p.paths:
        return "[error] op=blame 需要 paths（单个文件路径）"
    args = ["blame"]
    if p.ref:
        args.append(p.ref)
    args += ["--", p.paths[0]]
    return _finish(cfg, "blame", args, repo=resolve_path(cfg, p.repo))


def ls_files(p, cfg: Config) -> str:
    args = ["ls-files"]
    if p.paths:
        args += ["--", *p.paths]
    return _finish(cfg, "ls_files", args, repo=resolve_path(cfg, p.repo))


def reflog(p, cfg: Config) -> str:
    return _finish(cfg, "reflog", ["reflog", f"-n{p.limit}"], repo=resolve_path(cfg, p.repo))


def rev_parse(p, cfg: Config) -> str:
    if not p.ref:
        return "[error] op=rev_parse 需要 ref（如 HEAD、main、v1.0）"
    return _finish(cfg, "rev_parse", ["rev-parse", "--verify", p.ref], repo=resolve_path(cfg, p.repo))


def remote_list(p, cfg: Config) -> str:
    return _finish(cfg, "remote_list", ["remote", "-v"], repo=resolve_path(cfg, p.repo))


def branch_list(p, cfg: Config) -> str:
    return _finish(cfg, "branch_list", ["branch", "-vv"], repo=resolve_path(cfg, p.repo))


def tag_list(p, cfg: Config) -> str:
    return _finish(cfg, "tag_list", ["tag", "-n"], repo=resolve_path(cfg, p.repo))


def _resolve_base(cfg: Config, repo, ref: str | None) -> str | None:
    if ref:
        return ref if ref_exists(cfg, repo, ref) else None
    for name in cfg.protected:
        if ref_exists(cfg, repo, name):
            return name
    return None


def check(p, cfg: Config) -> str:
    """交回前自检：这个分支能不能直接开 PR。"""
    repo = resolve_path(cfg, p.repo)
    if not head_exists(cfg, repo):
        return "[check] rejected · policy 1 项不合规\n  - [repo-empty] 仓库还没有任何提交，无法交回。"

    branch = current_branch(cfg, repo)
    violations: list[policy.Violation] = []

    if branch is None:
        violations.append(
            policy.Violation("branch-detached", "block", "当前处于 detached HEAD。", "先 switch 到命名分支。")
        )
    elif policy.is_protected(branch, cfg.protected):
        violations.append(
            policy.Violation(
                "branch-protected",
                "block",
                f"{branch} 是保护分支，不能作为 PR 的来源分支。",
                'switch branch="feat/描述" start_point="..."。',
            )
        )
    else:
        violations += policy.check_branch_name(branch, cfg.protected)

    base = _resolve_base(cfg, repo, p.ref)
    changed: list[str] = []
    subjects: list[str] = []
    if base is None:
        violations.append(
            policy.Violation(
                "base-missing",
                "block",
                f"找不到基线分支（{p.ref or '/'.join(cfg.protected)}）。",
                "用 ref 指定基线，或先 fetch 再查。",
            )
        )
    elif branch:
        log = run_git(
            cfg, "check", ["log", "-n200", "--pretty=format:%s", f"{base}..HEAD"], repo=repo, read_only=True
        )
        subjects = [line for line in log.stdout.splitlines() if line.strip()]
        for subject in subjects:
            for item in policy.blocked(policy.check_commit_message(subject)):
                violations.append(
                    policy.Violation(
                        "msg-invalid", "block", f'提交 "{subject}" 不合规：{item.message}', item.fix
                    )
                )

        merges = run_git(
            cfg, "check", ["rev-list", "--merges", "-n1", f"{base}..HEAD"], repo=repo, read_only=True
        )
        if merges.stdout.strip():
            violations.append(
                policy.Violation(
                    "history-merge",
                    "block",
                    f"历史含 merge commit（对比 {base}），要求线性。",
                    f"op=rebase ref={base} 后重新检查。",
                )
            )

        diff = run_git(cfg, "check", ["diff", "--name-only", f"{base}...HEAD"], repo=repo, read_only=True)
        changed = [line for line in diff.stdout.splitlines() if line.strip()]
        if not changed:
            violations.append(
                policy.Violation("empty-diff", "block", f"与 {base} 没有任何差异。", "先提交改动。")
            )

    status = run_git(cfg, "status", ["status", "--porcelain=v2"], repo=repo, read_only=True)
    info = parse_status(status.stdout)
    if info.untracked:
        violations.append(
            policy.Violation(
                "untracked",
                "warn",
                f"有 {len(info.untracked)} 个未跟踪文件未纳入提交。",
                "确认是否 add；不需要则写进 .gitignore。",
            )
        )
    if info.staged or info.unstaged:
        violations.append(
            policy.Violation("dirty", "warn", "工作区有未提交改动。", "交回前先提交或 stash。")
        )

    body = "\n".join(
        [
            f"分支: {branch or '(detached)'}",
            f"基线: {base or '(未找到)'}",
            f"提交: {len(subjects)} 个",
            f"变更文件: {len(changed)} 个",
        ]
    )
    if policy.blocked(violations):
        return policy.rejected("check", violations) + "\n" + body
    return policy.annotate(f"[check] ok · 可交回\n{body}", violations)

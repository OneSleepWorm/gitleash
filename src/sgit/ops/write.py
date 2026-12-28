"""本地写操作（含 clone 与 rebase）。本地改动不设边界，只受 PR 规范约束。"""

from __future__ import annotations

from pathlib import Path

from .. import policy
from ..config import Config
from ..errors import diagnose
from ..format import parse_conflicts, render
from ..repo import current_branch, head_exists, resolve_path
from ..runner import run_git


def _finish(
    cfg: Config,
    op: str,
    args: list[str],
    *,
    repo: Path | None,
    stdin_text: str | None = None,
    echo_repo: bool = True,
) -> str:
    result = run_git(cfg, op, args, repo=repo, stdin_text=stdin_text)
    return render(result, diagnose(result), repo=str(repo) if repo and echo_repo else None)


def _finish_maybe_conflict(
    cfg: Config,
    op: str,
    args: list[str],
    *,
    repo: Path,
    abort_op: str,
    stdin_text: str | None = None,
) -> str:
    """merge / pull / rebase 失败时，把冲突文件清单作为正文返回，而不是只丢 stderr。"""
    result = run_git(cfg, op, args, repo=repo, stdin_text=stdin_text)
    diagnosis = diagnose(result)
    if result.exit_code == 0 or diagnosis.kind != "conflict":
        return render(result, diagnosis, repo=str(repo))

    status = run_git(cfg, "status", ["status", "--porcelain=v2"], repo=repo, read_only=True)
    conflicts = parse_conflicts(status.stdout)
    body = "冲突文件: " + str(len(conflicts))
    body += "".join(f"\n  {path}" for path in conflicts)
    body += f"\n解决后: add + commit；放弃: op={abort_op}"
    return render(result, diagnosis, body, repo=str(repo))


def _staged_paths(cfg: Config, repo: Path) -> list[str]:
    probe = run_git(cfg, "staged", ["diff", "--cached", "--name-only", "-z"], repo=repo, read_only=True)
    if probe.exit_code != 0:
        probe = run_git(cfg, "staged", ["ls-files", "--cached", "-z"], repo=repo, read_only=True)
    return [item for item in probe.stdout.split("\0") if item]


def _sizes(repo: Path, paths: list[str]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for path in paths:
        try:
            sizes[path] = (repo / path).stat().st_size
        except OSError:
            sizes[path] = 0
    return sizes


def _commit_violations(cfg: Config, p, repo: Path) -> list[policy.Violation]:
    violations: list[policy.Violation] = []
    branch = current_branch(cfg, repo)
    unborn = not head_exists(cfg, repo)

    # 空仓库的第一次提交属于仓库初始化，不受保护分支限制
    if not unborn:
        if branch is None:
            violations.append(
                policy.Violation(
                    "branch-detached",
                    "block",
                    "当前处于 detached HEAD，提交会脱离分支。",
                    "先 op=switch 到命名分支再提交。",
                )
            )
        elif policy.is_protected(branch, cfg.protected):
            violations.append(
                policy.Violation(
                    "branch-protected",
                    "block",
                    f"{branch} 是保护分支，不能直接提交（PR 规范）。",
                    f'先 switch branch="feat/描述" start_point="{branch}"。',
                )
            )
        else:
            violations += policy.check_branch_name(branch, cfg.protected)

    violations += policy.check_commit_message(p.message or "")
    staged = _staged_paths(cfg, repo)
    violations += policy.check_paths(staged, _sizes(repo, staged))
    violations += policy.check_mixed_scope(staged)
    if branch:
        subject = (p.message or "").strip().splitlines()[0] if (p.message or "").strip() else ""
        violations += policy.check_message_branch(branch, subject)

    check = run_git(cfg, "commit_check", ["diff", "--cached", "--check"], repo=repo, read_only=True)
    if "leftover conflict marker" in check.stdout:
        violations.append(
            policy.Violation(
                "conflict-marker",
                "block",
                "暂存内容里还有未解决的冲突标记（<<<<<<< 等）。",
                "解决冲突后重新 add，再提交。",
            )
        )
    elif check.exit_code != 0:
        violations.append(
            policy.Violation("whitespace", "warn", "暂存内容存在行尾空白。", "清理后再提交。")
        )
    return violations


def _branch_violations(cfg: Config, name: str) -> list[policy.Violation]:
    return policy.check_branch_name(name, cfg.protected)


def init(p, cfg: Config) -> str:
    path = resolve_path(cfg, p.repo)
    path.mkdir(parents=True, exist_ok=True)  # git -C 要求目录已存在
    args = ["init"]
    if p.branch:
        args += ["-b", p.branch]
    return _finish(cfg, "init", args, repo=path)


def clone(p, cfg: Config) -> str:
    if not p.url:
        return "[error] op=clone 需要 url"
    args = ["clone", p.url]
    if p.dest:
        args.append(str(resolve_path(cfg, p.dest)))
    return _finish(cfg, "clone", args, repo=cfg.root, echo_repo=False)


def add(p, cfg: Config) -> str:
    if p.paths:
        args = ["add", "--", *p.paths]
    else:
        args = ["add", "-A"]
    return _finish(cfg, "add", args, repo=resolve_path(cfg, p.repo))


def rm(p, cfg: Config) -> str:
    if not p.paths:
        return "[error] op=rm 需要 paths"
    return _finish(cfg, "rm", ["rm", "-r", "--", *p.paths], repo=resolve_path(cfg, p.repo))


def mv(p, cfg: Config) -> str:
    if not p.paths or len(p.paths) != 2:
        return "[error] op=mv 需要 paths=[源路径, 目标路径]"
    return _finish(cfg, "mv", ["mv", p.paths[0], p.paths[1]], repo=resolve_path(cfg, p.repo))


def commit(p, cfg: Config) -> str:
    if not p.message:
        return "[error] op=commit 需要 message"
    repo = resolve_path(cfg, p.repo)

    violations = _commit_violations(cfg, p, repo)
    if policy.blocked(violations):
        return policy.rejected("commit", violations)

    args = ["commit", "-F", "-"]
    if p.paths:
        args += ["--", *p.paths]
    out = _finish(cfg, "commit", args, repo=repo, stdin_text=p.message)
    return policy.annotate(out, violations)


def branch_create(p, cfg: Config) -> str:
    if not p.branch:
        return "[error] op=branch_create 需要 branch"
    if policy.blocked(policy.check_branch_name(p.branch, cfg.protected)):
        return policy.rejected("branch_create", _branch_violations(cfg, p.branch))
    args = ["branch"]
    if p.force:
        args.append("-f")
    args.append(p.branch)
    if p.start_point:
        args.append(p.start_point)
    return _finish(cfg, "branch_create", args, repo=resolve_path(cfg, p.repo))


def branch_delete(p, cfg: Config) -> str:
    if not p.branch:
        return "[error] op=branch_delete 需要 branch"
    return _finish(cfg, "branch_delete", ["branch", "-D" if p.force else "-d", p.branch], repo=resolve_path(cfg, p.repo))


def switch(p, cfg: Config) -> str:
    if not p.branch:
        return "[error] op=switch 需要 branch"
    # 只有在新建分支时才校验命名；切回保护分支是正常操作
    if p.start_point:
        violations = _branch_violations(cfg, p.branch)
        if policy.blocked(violations):
            return policy.rejected("switch", violations)

    args = ["switch"]
    if p.start_point:
        args += ["-C" if p.force else "-c", p.branch, p.start_point]
    else:
        args.append(p.branch)
    return _finish(cfg, "switch", args, repo=resolve_path(cfg, p.repo))


def restore(p, cfg: Config) -> str:
    if not p.paths:
        return "[error] op=restore 需要 paths"
    args = ["restore"]
    if p.staged:
        args.append("--staged")
    args += ["--", *p.paths]
    return _finish(cfg, "restore", args, repo=resolve_path(cfg, p.repo))


def reset(p, cfg: Config) -> str:
    args = ["reset", f"--{p.mode or 'mixed'}", p.ref or "HEAD"]
    return _finish(cfg, "reset", args, repo=resolve_path(cfg, p.repo))


def merge(p, cfg: Config) -> str:
    if not p.ref:
        return "[error] op=merge 需要 ref"
    args = ["merge"]
    if p.message:
        args += ["-m", p.message]
    else:
        args.append("--no-edit")
    args.append(p.ref)
    return _finish_maybe_conflict(
        cfg, "merge", args, repo=resolve_path(cfg, p.repo), abort_op="merge_abort"
    )


def merge_abort(p, cfg: Config) -> str:
    return _finish(cfg, "merge_abort", ["merge", "--abort"], repo=resolve_path(cfg, p.repo))


def rebase(p, cfg: Config) -> str:
    if not p.ref:
        return "[error] op=rebase 需要 ref（如 main、origin/main）"
    return _finish_maybe_conflict(
        cfg, "rebase", ["rebase", p.ref], repo=resolve_path(cfg, p.repo), abort_op="rebase_abort"
    )


def rebase_abort(p, cfg: Config) -> str:
    return _finish(cfg, "rebase_abort", ["rebase", "--abort"], repo=resolve_path(cfg, p.repo))


def clean(p, cfg: Config) -> str:
    args = ["clean", "-fd"]
    if p.force:
        args.append("-x")
    return _finish(cfg, "clean", args, repo=resolve_path(cfg, p.repo))


def stash_save(p, cfg: Config) -> str:
    args = ["stash", "push"]
    if p.message:
        args += ["-m", p.message]
    if p.paths:
        args += ["--", *p.paths]
    return _finish(cfg, "stash_save", args, repo=resolve_path(cfg, p.repo))


def stash_pop(p, cfg: Config) -> str:
    return _finish(cfg, "stash_pop", ["stash", "pop"], repo=resolve_path(cfg, p.repo))


def stash_list(p, cfg: Config) -> str:
    return _finish(cfg, "stash_list", ["stash", "list"], repo=resolve_path(cfg, p.repo))


def stash_drop(p, cfg: Config) -> str:
    args = ["stash", "drop"]
    if p.ref:
        args.append(p.ref)
    return _finish(cfg, "stash_drop", args, repo=resolve_path(cfg, p.repo))


def tag_create(p, cfg: Config) -> str:
    if not p.branch:
        return "[error] op=tag_create 需要 branch（tag 名）"
    args = ["tag"]
    if p.force:
        args.append("-f")
    if p.message:
        args += ["-a", "-F", "-"]
    args.append(p.branch)
    if p.ref:
        args.append(p.ref)
    return _finish(cfg, "tag_create", args, repo=resolve_path(cfg, p.repo), stdin_text=p.message if p.message else None)


def tag_delete(p, cfg: Config) -> str:
    if not p.branch:
        return "[error] op=tag_delete 需要 branch（tag 名）"
    return _finish(cfg, "tag_delete", ["tag", "-d", p.branch], repo=resolve_path(cfg, p.repo))


def remote_add(p, cfg: Config) -> str:
    if not p.url:
        return "[error] op=remote_add 需要 url"
    return _finish(cfg, "remote_add", ["remote", "add", p.remote, p.url], repo=resolve_path(cfg, p.repo))


def remote_remove(p, cfg: Config) -> str:
    return _finish(cfg, "remote_remove", ["remote", "remove", p.remote], repo=resolve_path(cfg, p.repo))

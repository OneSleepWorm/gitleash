"""网络读操作：clone 在 write 里；这里只剩 fetch / ls_remote / pull。

远端写（push 与 PR）不在这里，集中在 ops/pr.py：那道口子要过白名单与撞名探测。
"""

from __future__ import annotations

from pathlib import Path

from ..config import Config
from ..errors import diagnose
from ..format import parse_conflicts, render
from ..repo import resolve_path
from ..runner import run_git


def _finish(cfg: Config, op: str, args: list[str], *, repo: Path) -> str:
    result = run_git(cfg, op, args, repo=repo)
    return render(result, diagnose(result), repo=str(repo))


def fetch(p, cfg: Config) -> str:
    args = ["fetch", "--prune", p.remote]
    if p.branch:
        args.append(p.branch)
    return _finish(cfg, "fetch", args, repo=resolve_path(cfg, p.repo))


def ls_remote(p, cfg: Config) -> str:
    target = p.url or p.remote
    if not target:
        return "[error] op=ls_remote 需要 url 或 remote"
    return _finish(cfg, "ls_remote", ["ls-remote", "--heads", target], repo=resolve_path(cfg, p.repo))


def pull(p, cfg: Config) -> str:
    args = ["pull", "--no-rebase", "--no-edit", p.remote]
    if p.branch:
        args.append(p.branch)
    repo = resolve_path(cfg, p.repo)
    result = run_git(cfg, "pull", args, repo=repo)
    diagnosis = diagnose(result)
    if result.exit_code == 0 or diagnosis.kind != "conflict":
        return render(result, diagnosis, repo=str(repo))

    status = run_git(cfg, "status", ["status", "--porcelain=v2"], repo=repo, read_only=True)
    conflicts = parse_conflicts(status.stdout)
    body = f"冲突文件: {len(conflicts)}" + "".join(f"\n  {path}" for path in conflicts)
    body += "\n解决后: add + commit；放弃: op=reset mode=hard ref=HEAD（或 merge_abort）"
    return render(result, diagnosis, body, repo=str(repo))

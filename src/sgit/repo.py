"""仓库与路径解析。"""

from __future__ import annotations

from pathlib import Path

from .config import Config
from .runner import run_git


def resolve_path(cfg: Config, raw: str | None) -> Path:
    """repo/dest 参数解析：相对 SGIT_ROOT 或绝对路径。不设边界，由调用方自负。"""
    if not raw:
        return cfg.root
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = cfg.root / path
    return path.resolve()


def current_branch(cfg: Config, repo: Path) -> str | None:
    """当前分支名；detached HEAD 返回 None。"""
    probe = run_git(cfg, "branch", ["symbolic-ref", "--short", "-q", "HEAD"], repo=repo, read_only=True)
    name = probe.stdout.strip()
    return name if probe.exit_code == 0 and name else None


def head_exists(cfg: Config, repo: Path) -> bool:
    """HEAD 是否已指向提交（空仓库返回 False）。"""
    probe = run_git(cfg, "rev_parse", ["rev-parse", "--verify", "-q", "HEAD"], repo=repo, read_only=True)
    return probe.exit_code == 0


def ref_exists(cfg: Config, repo: Path, ref: str) -> bool:
    probe = run_git(cfg, "rev_parse", ["rev-parse", "--verify", "-q", ref], repo=repo, read_only=True)
    return probe.exit_code == 0

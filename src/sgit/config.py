"""运行时配置：能力集在构建期固定，这里只保留行为参数与规范配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# 保护分支：不允许在其上直接提交，必须走新分支（PR 规范）
DEFAULT_PROTECTED = ("main", "master")

# 远端写操作的白名单仓库：不配置就等于关闭 push / PR
DEFAULT_REPO = ""


@dataclass(frozen=True)
class Config:
    root: Path
    protected: tuple[str, ...]
    timeout: float
    net_timeout: float
    max_chars: int
    gpg_sign: bool
    # 白名单仓库 owner/repo；与远端地址对不上就拒绝任何远端写操作
    repo_slug: str = DEFAULT_REPO
    # PR 的目标分支，缺省取第一个保护分支
    base: str = DEFAULT_PROTECTED[0]
    # token 只从环境读，永不落盘、永不回显，所以不进 repr
    gh_token: str = field(default="", repr=False)


def load_config(environ: dict[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ

    root_raw = env.get("SGIT_ROOT")
    root = Path(root_raw).expanduser().resolve() if root_raw else Path.cwd().resolve()

    raw_protected = env.get("SGIT_PROTECTED", ",".join(DEFAULT_PROTECTED))
    protected = tuple(part.strip() for part in raw_protected.split(",") if part.strip())
    protected = protected or DEFAULT_PROTECTED

    token = env.get("SGIT_GH_TOKEN") or env.get("GH_TOKEN") or ""

    return Config(
        root=root,
        protected=protected,
        timeout=float(env.get("SGIT_TIMEOUT", "60")),
        net_timeout=float(env.get("SGIT_NET_TIMEOUT", "300")),
        max_chars=int(env.get("SGIT_MAX_CHARS", "40000")),
        gpg_sign=env.get("SGIT_GPG_SIGN", "0") == "1",
        repo_slug=(env.get("SGIT_REPO") or DEFAULT_REPO).strip(),
        base=(env.get("SGIT_BASE") or protected[0]).strip(),
        gh_token=token.strip(),
    )

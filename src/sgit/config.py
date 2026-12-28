"""运行时配置：能力集在构建期固定，这里只保留行为参数与规范配置。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# 保护分支：不允许在其上直接提交，必须走新分支（PR 规范）
DEFAULT_PROTECTED = ("main", "master")


@dataclass(frozen=True)
class Config:
    root: Path
    protected: tuple[str, ...]
    timeout: float
    net_timeout: float
    max_chars: int
    gpg_sign: bool


def load_config(environ: dict[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ

    root_raw = env.get("SGIT_ROOT")
    root = Path(root_raw).expanduser().resolve() if root_raw else Path.cwd().resolve()

    raw_protected = env.get("SGIT_PROTECTED", ",".join(DEFAULT_PROTECTED))
    protected = tuple(part.strip() for part in raw_protected.split(",") if part.strip())

    return Config(
        root=root,
        protected=protected or DEFAULT_PROTECTED,
        timeout=float(env.get("SGIT_TIMEOUT", "60")),
        net_timeout=float(env.get("SGIT_NET_TIMEOUT", "300")),
        max_chars=int(env.get("SGIT_MAX_CHARS", "40000")),
        gpg_sign=env.get("SGIT_GPG_SIGN", "0") == "1",
    )

"""GitHub REST 最小客户端：标准库 urllib，只做 sgit 用得到的那几个调用。

三道自限，配合 fine-grained PAT 的仓库范围构成双层防护：
1. 域名写死 api.github.com，不接受调用方传入地址；
2. 仓库只认 SGIT_REPO 白名单，远端地址对不上就拒绝；
3. token 只从环境读，不进 repr、不进返回体，失败信息统一脱敏。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .config import Config

API_ROOT = "https://api.github.com"

# 远端地址 → (host, owner, repo)。支持 scp 风格与 https/ssh 三种，本地路径返回 None
_REMOTE_RE = re.compile(
    r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/]+@)?(?P<host>[^:/]+)[:/](?P<path>.+)$"
)


class GithubError(Exception):
    """可预期的 API 失败：kind 用于分支判断，message/hint 直接回给调用方。"""

    def __init__(self, kind: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.hint = hint


def parse_remote(url: str) -> tuple[str, str, str] | None:
    """把 git 远端地址解析为 (host, owner, repo)；本地路径之类的非远端地址返回 None。"""
    raw = url.strip()
    scheme = raw.split("://", 1)[0].lower() if "://" in raw else ""
    if scheme and scheme not in {"http", "https", "ssh", "git"}:
        return None
    if not scheme and raw.startswith(("/", ".", "~")):
        return None

    match = _REMOTE_RE.match(raw)
    if not match:
        return None
    path = match.group("path").strip("/").removesuffix(".git")
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2:
        return None
    return match.group("host").lower(), parts[-2], parts[-1]


def repo_path(slug: str) -> str:
    owner, _, name = slug.partition("/")
    return f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}"


def scrub(cfg: Config, text: str) -> str:
    """把 token 从任何要回显的文本里抹掉。"""
    if cfg.gh_token and cfg.gh_token in text:
        return text.replace(cfg.gh_token, "***")
    return text


def call(cfg: Config, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """发一个 API 请求并返回解析后的 JSON。失败一律抛 GithubError。"""
    if not cfg.gh_token:
        raise GithubError(
            "no-token",
            "没有可用的 GitHub token（SGIT_GH_TOKEN / GH_TOKEN 都为空）。",
            "remote 写操作已关闭；让操作者注入 fine-grained PAT：Contents 读写 + Pull requests 读写 + Metadata 只读。",
        )

    data = None
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {cfg.gh_token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sgit",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(API_ROOT + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=cfg.net_timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise _translate(cfg, exc) from None
    except urllib.error.URLError as exc:
        raise GithubError(
            "network",
            f"连不上 api.github.com：{exc.reason}",
            "检查网络或代理；本地 git op 不受影响。",
        ) from None
    except TimeoutError:
        # 响应头已到、正文卡住时 read() 抛裸 TimeoutError，同样翻译成 network，
        # 让调用方走降级路径，而不是整个 op 崩掉。
        raise GithubError(
            "network",
            "api.github.com 响应超时。",
            "检查网络或代理，稍后重试；本地 git op 不受影响。",
        ) from None

    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        raise GithubError("bad-response", "GitHub 返回的不是 JSON。", "稍后重试。") from None


def _translate(cfg: Config, exc: urllib.error.HTTPError) -> GithubError:
    headers: Any = exc.headers or {}
    try:
        detail = json.loads(exc.read().decode("utf-8") or "{}")
    except (json.JSONDecodeError, AttributeError, OSError):
        detail = {}
    message = scrub(cfg, str(detail.get("message") or exc.reason or ""))

    if exc.code == 401:
        return GithubError(
            "auth",
            f"token 无效或已过期（401）：{message}",
            "让操作者重新生成 fine-grained PAT 并更新 SGIT_GH_TOKEN。",
        )
    if exc.code == 403:
        if headers.get("X-RateLimit-Remaining") == "0":
            reset = headers.get("X-RateLimit-Reset", "?")
            return GithubError(
                "rate-limit",
                "API 速率限制已用尽（403）。",
                f"等到 X-RateLimit-Reset（unix {reset}）之后重试。",
            )
        return GithubError(
            "forbidden",
            f"token 缺少所需权限（403）：{message}",
            "fine-grained PAT 需要 Contents: Write、Pull requests: Write、Metadata: Read；"
            "另外不要给它 Administration / Workflows / Secrets。",
        )
    if exc.code == 404:
        return GithubError(
            "not-found",
            f"仓库或 PR 不存在，或 token 无权访问（404）：{message}",
            "核对 SGIT_REPO 拼写，以及 token 的仓库选择范围。",
        )
    if exc.code == 422:
        return GithubError(
            "invalid",
            f"请求被拒绝（422）：{message}",
            "常见原因：head 与 base 之间没有新提交、同 head 的 PR 已存在、base 分支不存在。",
        )
    return GithubError("http", f"GitHub API 返回 {exc.code}：{message}")

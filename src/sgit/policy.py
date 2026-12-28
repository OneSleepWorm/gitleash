"""PR 规范：分支命名、提交信息、提交内容、线性历史。

纯函数，不做 IO；由 ops 层收集事实后调用，返回 Violation 列表。
block = 硬拦截（PR 一定不可合并，或改正成本很低）
warn  = 启发式判断，可能误伤，只提示
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 分支与提交共用的类型前缀（Conventional Commits）
TYPES = ("feat", "fix", "refactor", "perf", "docs", "test", "build", "ci", "chore", "revert")

RESERVED_BRANCHES = {"main", "master", "dev", "develop", "trunk", "head", "mainline"}

BRANCH_RE = re.compile(r"^(?P<type>[a-z]+)/(?P<slug>[a-z0-9][a-z0-9-]{2,39})$")
COMMIT_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[a-z0-9._/-]+)\))?(?P<breaking>!)?: (?P<subject>.+)$"
)

MAX_SUBJECT = 72
MAX_BODY_LINE = 72

# 只有标题空洞的提交，一律视为无效描述
EMPTY_SUBJECTS = {
    "update",
    "updates",
    "update code",
    "fix",
    "fixed",
    "fix bug",
    "fix bugs",
    "bugfix",
    "wip",
    "test",
    "tests",
    "changes",
    "change",
    "misc",
    "tmp",
    "temp",
    "commit",
    "修改",
    "更新",
    "提交",
    "修复",
    "测试",
}

SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")
SENSITIVE_NAMES = {
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials",
    "credentials.json",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
}
SAFE_ENV_SUFFIXES = (".example", ".sample", ".template", ".dist")

# 不该进版本库的目录
JUNK_DIRS = (".git/", ".venv/", "venv/", "node_modules/", "__pycache__/", ".pytest_cache/", ".mypy_cache/")

LARGE_BLOCK = 5 * 1024 * 1024
LARGE_WARN = 1 * 1024 * 1024


@dataclass(frozen=True)
class Violation:
    code: str
    level: str  # block | warn
    message: str
    fix: str = ""


def _violation(code: str, level: str, message: str, fix: str = "") -> Violation:
    return Violation(code=code, level=level, message=message, fix=fix)


def is_protected(branch: str, protected: tuple[str, ...]) -> bool:
    return branch in protected or branch in RESERVED_BRANCHES


def check_branch_name(name: str, protected: tuple[str, ...]) -> list[Violation]:
    """新建分支名必须 <type>/<slug>，且不能占用保留名。"""
    out: list[Violation] = []
    if is_protected(name, protected):
        out.append(
            _violation(
                "branch-reserved",
                "block",
                f"分支名 {name!r} 是保留名，不能用于工作分支。",
                'switch branch="feat/描述" start_point="main"',
            )
        )
        return out

    match = BRANCH_RE.match(name)
    if not match:
        out.append(
            _violation(
                "branch-format",
                "block",
                f"分支名 {name!r} 不符合 <type>/<slug> 格式。",
                f"type 取 {'/'.join(TYPES)} 之一，slug 用小写字母数字与 -（3-40 字符），如 feat/add-policy。",
            )
        )
        return out

    if match.group("type") not in TYPES:
        out.append(
            _violation(
                "branch-type",
                "block",
                f"分支类型 {match.group('type')!r} 不在约定集合内。",
                f"可用类型: {', '.join(TYPES)}",
            )
        )
    return out


def check_commit_message(message: str) -> list[Violation]:
    """Conventional Commits：type(scope)!: subject，subject 英文、简短、非空词。"""
    out: list[Violation] = []
    lines = message.strip().splitlines()
    if not lines:
        return [_violation("msg-empty", "block", "提交信息为空。", 'commit message="feat: 具体改动"')]

    subject = lines[0].rstrip()
    match = COMMIT_RE.match(subject)
    if not match:
        out.append(
            _violation(
                "msg-format",
                "block",
                f"标题 {subject!r} 不符合 Conventional Commits 格式。",
                '形如 "feat: add policy module" / "fix(cli): handle empty args"。',
            )
        )
    else:
        if match.group("type") not in TYPES:
            out.append(
                _violation(
                    "msg-type",
                    "block",
                    f"提交类型 {match.group('type')!r} 不在约定集合内。",
                    f"可用类型: {', '.join(TYPES)}",
                )
            )
        body_text = match.group("subject").strip()
        if body_text.lower().rstrip(".") in EMPTY_SUBJECTS:
            out.append(
                _violation(
                    "msg-vague",
                    "block",
                    f"标题 {body_text!r} 没有说明具体改动。",
                    "写成“改了什么 + 为什么”，如 \"feat: reject commits on main\"。",
                )
            )
        if body_text.endswith((".", "。")):
            out.append(
                _violation("msg-period", "block", "标题结尾不要加句号。", "去掉结尾的句号。")
            )
        if len(subject) > MAX_SUBJECT:
            out.append(
                _violation(
                    "msg-long",
                    "block",
                    f"标题 {len(subject)} 字符，超过 {MAX_SUBJECT} 上限。",
                    "把细节移到 body；标题只留一句结论。",
                )
            )

    if len(lines) > 1:
        if lines[1].strip():
            out.append(
                _violation("msg-blankline", "block", "标题与正文之间必须空一行。", "在第二行留空。")
            )
        for index, line in enumerate(lines[2:], start=3):
            if len(line) > MAX_BODY_LINE:
                out.append(
                    _violation(
                        "msg-body-long",
                        "warn",
                        f"正文第 {index} 行 {len(line)} 字符，超过 {MAX_BODY_LINE}。",
                        "正文按 72 列换行。",
                    )
                )
    return out


def check_paths(paths: list[str], sizes: dict[str, int] | None = None) -> list[Violation]:
    """禁止提交凭据类文件、依赖目录、超大文件。"""
    sizes = sizes or {}
    out: list[Violation] = []

    for path in paths:
        normalized = path.replace("\\", "/")
        name = normalized.rsplit("/", 1)[-1]
        lower = name.lower()

        if any(part in normalized for part in JUNK_DIRS):
            out.append(
                _violation(
                    "path-junk",
                    "block",
                    f"{path} 属于不应入库的目录。",
                    "从暂存区移除（restore staged=true），并检查 .gitignore。",
                )
            )
            continue

        if lower in SENSITIVE_NAMES or lower.endswith(SENSITIVE_SUFFIXES):
            out.append(
                _violation(
                    "path-secret",
                    "block",
                    f"{path} 疑似凭据文件，禁止提交。",
                    "从暂存区移除；如为模板，改名为 .env.example 之类。",
                )
            )
            continue

        if lower.startswith(".env.") and not lower.endswith(SAFE_ENV_SUFFIXES):
            out.append(
                _violation(
                    "path-secret",
                    "block",
                    f"{path} 疑似环境变量文件，禁止提交。",
                    "只提交 .env.example / .env.sample。",
                )
            )
            continue

        size = sizes.get(path, 0)
        if size >= LARGE_BLOCK:
            out.append(
                _violation(
                    "path-large",
                    "block",
                    f"{path} 大小 {size / 1048576:.1f} MiB，超过 5 MiB 上限。",
                    "改用 Git LFS，或确认该文件是否应入库。",
                )
            )
        elif size >= LARGE_WARN:
            out.append(
                _violation(
                    "path-large",
                    "warn",
                    f"{path} 大小 {size / 1048576:.1f} MiB，偏大。",
                    "确认必要性；二进制资源建议走 LFS。",
                )
            )
    return out


def check_message_branch(branch: str, subject: str) -> list[Violation]:
    """分支类型与提交类型应一致（fix/ 分支里出现 feat:）。"""
    branch_match = BRANCH_RE.match(branch)
    commit_match = COMMIT_RE.match(subject)
    if not branch_match or not commit_match:
        return []
    branch_type = branch_match.group("type")
    commit_type = commit_match.group("type")
    if branch_type == commit_type:
        return []
    if branch_type in {"feat", "fix"} and commit_type in {"test", "docs", "chore", "ci", "build"}:
        return []
    return [
        _violation(
            "branch-type-mismatch",
            "warn",
            f"分支类型 {branch_type} 与提交类型 {commit_type} 不一致。",
            "确认改动性质，必要时拆成多个提交或换分支。",
        )
    ]


def check_mixed_scope(paths: list[str]) -> list[Violation]:
    """一次提交横跨太多顶层目录，疑似夹带无关改动。"""
    tops = {path.split("/", 1)[0] for path in paths if "/" in path}
    if len(tops) <= 3:
        return []
    return [
        _violation(
            "mixed-scope",
            "warn",
            f"本次提交涉及 {len(tops)} 个顶层目录：{', '.join(sorted(tops))}。",
            "一个提交只做一件事，便于评审与回滚。",
        )
    ]


def blocked(violations: list[Violation]) -> list[Violation]:
    return [v for v in violations if v.level == "block"]


def rejected(op: str, violations: list[Violation]) -> str:
    """硬拦截时的返回体：说明哪条规范没过、怎么改。"""
    blocks = blocked(violations)
    lines = [f"[{op}] rejected · policy {len(blocks)} 项不合规"]
    for item in blocks:
        lines.append(f"  - [{item.code}] {item.message}")
        if item.fix:
            lines.append(f"    修正: {item.fix}")
    warns = [v for v in violations if v.level == "warn"]
    if warns:
        lines.append("warn:")
        lines.extend(f"  - [{v.code}] {v.message}" for v in warns)
    return "\n".join(lines)


def annotate(text: str, violations: list[Violation]) -> str:
    """执行成功但有告警时，把告警附在返回体末尾。"""
    warns = [v for v in violations if v.level == "warn"]
    if not warns:
        return text
    lines = [text, "policy warn:"]
    lines.extend(f"  - [{v.code}] {v.message}" for v in warns)
    return "\n".join(lines)

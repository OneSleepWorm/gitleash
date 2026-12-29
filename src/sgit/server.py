"""sgit：面向受限子代理的 Git MCP server。

没有权限档位：能做什么由代码里注册的 op 决定，改不了。
远端写只有「推分支 + 开 PR + 查 PR 状态」三个口子，且只对 SGIT_REPO 白名单仓库生效；
合并权在人，sgit 不实现 merge / approve。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from mcp.server import MCPServer
from pydantic import StrictInt

from .config import load_config
from .ops import net, pr, read, write

mcp = MCPServer(
    "sgit",
    instructions=(
        "本地 Git 操作工具。所有 git 动作都通过 sgit 一个工具完成，用 op 选择动作。"
        "本地改动不设边界：路径任意、reset --hard / clean -fdx 都可用。"
        "远端读：clone/fetch/pull/ls_remote。远端写：push 分支、pr_create 开 PR、pr_status 查 PR，"
        "只对 SGIT_REPO 白名单仓库生效。"
        "push 前会探测远端同名分支：远端有你没有的提交就报错，此时换 slug 开关分支，不要强推。"
        "提交受 PR 规范硬约束：不能直接提交到 main/master，必须 switch 到 <type>/<slug> 分支；"
        "提交信息与 PR 标题都必须是 Conventional Commits；凭据文件与超大文件会被拒绝。"
        "合并与审批由人负责，sgit 没有合并能力。交回前用 op=check 自检。"
    ),
)


@dataclass
class Params:
    op: str
    repo: str | None = None
    url: str | None = None
    dest: str | None = None
    remote: str = "origin"
    paths: list[str] | None = None
    message: str | None = None
    ref: str | None = None
    branch: str | None = None
    start_point: str | None = None
    mode: str = "mixed"
    staged: bool = False
    stat: bool = False
    limit: int = 20
    max_chars: int | None = None
    force: bool = False
    title: str | None = None
    body: str | None = None
    number: int | None = None


_READ_OPS = {
    "status": read.status,
    "diff": read.diff,
    "log": read.log,
    "show": read.show,
    "blame": read.blame,
    "ls_files": read.ls_files,
    "reflog": read.reflog,
    "rev_parse": read.rev_parse,
    "remote_list": read.remote_list,
    "branch_list": read.branch_list,
    "tag_list": read.tag_list,
    "check": read.check,
}

_WRITE_OPS = {
    "init": write.init,
    "clone": write.clone,
    "add": write.add,
    "rm": write.rm,
    "mv": write.mv,
    "commit": write.commit,
    "branch_create": write.branch_create,
    "branch_delete": write.branch_delete,
    "switch": write.switch,
    "restore": write.restore,
    "reset": write.reset,
    "merge": write.merge,
    "merge_abort": write.merge_abort,
    "rebase": write.rebase,
    "rebase_abort": write.rebase_abort,
    "clean": write.clean,
    "stash_save": write.stash_save,
    "stash_pop": write.stash_pop,
    "stash_list": write.stash_list,
    "stash_drop": write.stash_drop,
    "tag_create": write.tag_create,
    "tag_delete": write.tag_delete,
    "remote_add": write.remote_add,
    "remote_remove": write.remote_remove,
}

_NET_OPS = {
    "fetch": net.fetch,
    "ls_remote": net.ls_remote,
    "pull": net.pull,
    "push": pr.push,
    "pr_create": pr.pr_create,
    "pr_status": pr.pr_status,
}

_HANDLERS = {**_READ_OPS, **_WRITE_OPS, **_NET_OPS}


def unknown_message(op: str) -> str:
    return f"[error] unknown op: {op!r}\n可用 op: {', '.join(_HANDLERS)}"


@mcp.tool()
def sgit(
    op: str,
    repo: str | None = None,
    url: str | None = None,
    dest: str | None = None,
    remote: str = "origin",
    paths: list[str] | None = None,
    message: str | None = None,
    ref: str | None = None,
    branch: str | None = None,
    start_point: str | None = None,
    mode: str = "mixed",
    staged: bool = False,
    stat: bool = False,
    limit: int = 20,
    max_chars: int | None = None,
    force: bool = False,
    title: str | None = None,
    body: str | None = None,
    number: StrictInt | None = None,
) -> str:
    """执行一个 git 操作。

    op 取值：
      只读: status, diff, log, show, blame, ls_files, reflog, rev_parse,
            remote_list, branch_list, tag_list, check
      本地写: init, clone, add, rm, mv, commit, branch_create, branch_delete,
            switch, restore, reset, merge, merge_abort, rebase, rebase_abort,
            clean, stash_save, stash_pop, stash_list, stash_drop,
            tag_create, tag_delete, remote_add, remote_remove
      远端读: fetch, ls_remote, pull
      远端写: push, pr_create, pr_status（只对 SGIT_REPO 白名单仓库）

    常用参数组合：
      status                     查看工作区与分支状态
      diff [paths] [staged]      查看差异；staged=true 看暂存区
      log [limit] [ref]          查看提交历史
      add paths=["a.py"]         暂存文件；不传 paths 等价 add -A
      commit message="feat: xxx" 提交（消息走 stdin，无需引号转义）
      switch branch="feat/x" start_point="main"   新建并切换（分支名受规范校验）
      clone url="<repo>" dest="agents/a1/proj"    克隆到自己的目录
      rebase ref="main"          把当前分支重放到 main 上（冲突时返回清单）
      push                       推当前分支；远端同名分支有你没有的提交就报错
      pr_create title="feat: x" body="..."        开 PR（head=当前分支，base=SGIT_BASE）
      pr_status [number=4]       查 PR：state / merged / mergeable / CI / 评审与行内评论；不传 number 查当前分支的 PR
      check ref="main"           交回前自检：分支名、提交信息、线性历史、差异非空

    repo/dest 相对 SGIT_ROOT（缺省为当前目录），也可传绝对路径。
    返回体首行是 [op] 状态 · exit=N · 耗时 · repo=<绝对路径>，其后是命令输出与 hint。
    """
    params = Params(
        op=op,
        repo=repo,
        url=url,
        dest=dest,
        remote=remote,
        paths=paths,
        message=message,
        ref=ref,
        branch=branch,
        start_point=start_point,
        mode=mode,
        staged=staged,
        stat=stat,
        limit=limit,
        max_chars=max_chars,
        force=force,
        title=title,
        body=body,
        number=number,
    )
    return handle(params)


def handle(params: Params) -> str:
    cfg = load_config()
    if params.max_chars is not None:
        cfg = replace(cfg, max_chars=params.max_chars)

    handler = _HANDLERS.get(params.op)
    if handler is None:
        return unknown_message(params.op)
    return handler(params, cfg)

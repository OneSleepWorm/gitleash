# sgit — 面向受限子代理的 Git MCP 工具

## 一、摘要

子任务代理（Explore 等）没有 Shell 权限，无法执行 git 命令，导致在 Git 项目中只能读文件、不能查状态/看 diff/提交。本项目实现一个 stdio MCP server `sgit`，把 git 操作封装成一个 MCP 工具，供受限代理调用。

**定位（V1.1）**：不是沙箱，也不是权限系统。三句话：

1. **本地随便玩** —— 路径任意、`reset --hard`、`clean -fdx`、`branch -D` 都放开。本地破坏与远端无关，由调用方自负。
2. **远端没有钥匙** —— 只保留读操作；`push` 在代码里不存在。进程只带只读凭据，物理上也不具备写权限。
3. **产出符合 PR 规范** —— 分支命名、提交信息、敏感文件、线性历史由 `policy.py` 硬拦截，保证 agent 交回的分支能直接开 PR。

| 决策项 | 结论 |
|---|---|
| 本地读写 | 全部按正常 git 行为提供，不加位置/动作限制 |
| 仓库路径 | `repo` / `dest` 可传任意绝对路径，不设工作区边界 |
| 网络 | 只读：`clone` / `fetch` / `pull` / `ls_remote`；**不实现 `push`**，发布权在人 |
| 物理边界 | 只读凭据（read-only deploy key / fine-grained PAT 仅 Contents:Read），服务端拒绝写 |
| 权限档位 | **取消**。能做什么由代码里注册的 op 决定，没有任何环境变量能改 |
| PR 规范 | 硬拦截为主，启发式判断只告警；详见第四节 |
| 历史形态 | 要求线性：不允许多余 merge commit，同步基线用 `rebase` |
| 提交信息 | Conventional Commits，subject 用英文 |
| DCO | 不要求 `Signed-off-by` |
| 技术栈 | Python 3.12 + uv + 官方 `mcp` SDK 2.x（`from mcp.server import MCPServer`） |
| 接口形态 | **仅 1 个工具** `sgit`，用 `op` 枚举区分动作 |

## 二、为什么删掉权限档位

v1 用 `read/write/network` 三档 + `SGIT_PROFILE` 控制网络。问题在于档位是策略层，策略层天生可配置、可绕过：

- 忘了设 `SGIT_PROFILE` → 默认 `dev`，网络全开；
- profile 名拼错 → 静默回落到 `dev`；
- `SGIT_PERMISSIONS` 写了非法档位 → 抛裸异常；
- 返回体还教调用方怎么开权限。

V1.1 把"能不能做"从运行时判断改成**构建期事实**：网络写操作不存在，网络读操作只能靠只读凭据成功。没有任何开关可以打开它。

## 三、能力边界

| 能力 | 现状 | 说明 |
|---|---|---|
| 本地读 | 12 个 op | 含 `check`（交回自检） |
| 本地写 | 24 个 op | 含 `clone`、`rebase`；破坏性操作不额外拆分 |
| 网络读 | 3 个 op | `fetch` / `pull` / `ls_remote`；`clone` 在写组 |
| 网络写 | **无** | `push` 不是 op，调用返回 `unknown op` |
| 位置限制 | **无** | 相对 `SGIT_ROOT` 或绝对路径均可 |
| 规范约束 | 硬拦截 + 告警 | 见第四节，作用于 `commit` / `switch` / `branch_create` / `check` |

`sgit` 不读取任何"权限"类环境变量。唯一的运行时配置是行为参数与规范配置：

| 变量 | 默认 | 作用 |
|---|---|---|
| `SGIT_ROOT` | 进程 cwd | `repo` / `dest` 的相对基准 |
| `SGIT_PROTECTED` | `main,master` | 保护分支清单（规范配置，不是权限） |
| `SGIT_TIMEOUT` | 60 | 本地 op 超时秒数 |
| `SGIT_NET_TIMEOUT` | 300 | 网络 op 超时秒数 |
| `SGIT_MAX_CHARS` | 40000 | 返回体字符上限 |
| `SGIT_GPG_SIGN` | 0 | 置 1 时不强制关闭签名 |

## 四、PR 规范（policy.py）

纯函数模块，不做 IO：ops 层收集事实后调用，返回 `Violation(code, level, message, fix)`。

**block = 硬拦截**（PR 一定不可合并，或改正成本很低）；**warn = 只提示**（启发式，可能误伤）。

### 4.1 分支

| 条款 | 级别 |
|---|---|
| 不能在保护分支（`main`/`master`/`SGIT_PROTECTED`）上提交 | block |
| 不能在 detached HEAD 上提交 | block |
| 新分支名必须匹配 `<type>/<slug>`，type ∈ `feat fix refactor perf docs test build ci chore revert`，slug 为小写字母数字与 `-`（3–40 字符） | block |
| 不能用保留名（`main` `master` `dev` `develop` `trunk` …） | block |
| 分支类型与提交类型应一致 | warn |

空仓库的第一次提交属于初始化，不受保护分支限制（否则 `init` 之后无法产生首个提交）。

### 4.2 提交信息

| 条款 | 级别 |
|---|---|
| 必须符合 Conventional Commits：`type(scope)!: subject` | block |
| type 在约定集合内 | block |
| subject 不能是 `update` / `fix bug` / `wip` / `test` 这类空词 | block |
| subject 结尾不加句号 | block |
| subject ≤ 72 字符 | block |
| 标题与正文之间必须空一行 | block |
| 正文每行 ≤ 72 字符 | warn |

### 4.3 内容

| 条款 | 级别 |
|---|---|
| 禁止 `.env`、`*.pem`、`*.key`、`*_rsa`、`*.p12`、`credentials*`、`.npmrc`、`.pypirc` 等 | block |
| `.env.example` / `.env.sample` / `.env.template` / `.env.dist` 放行 | — |
| 禁止 `.git/`、`.venv/`、`node_modules/`、`__pycache__/`、`.pytest_cache/` 等目录 | block |
| 单文件 ≥ 5 MiB 拒绝，1–5 MiB 告警 | block / warn |
| 暂存内容含 `<<<<<<<` 等冲突标记 | block |
| 暂存内容有行尾空白 | warn |
| 一次提交横跨 3 个以上顶层目录 | warn |

### 4.4 交回自检（op=check）

只读 op，回答"这个分支能不能开 PR"：分支名合规、不在保护分支、范围内所有提交信息合规、与基线差异非空、无 merge commit；未跟踪文件与未提交改动给 warn。

找不到基线时（`ref` 未给且保护分支都不存在）报 `base-missing`，不猜测。

## 五、项目结构

```
.
├── pyproject.toml              # requires-python>=3.12；dependencies=["mcp>=2.4,<3"]；dev pytest
├── uv.lock
├── .trae/mcp.json              # Trae 注册配置（uv run + SGIT_ROOT）
├── .github/workflows/ci.yml    # build + ruff + mypy + pytest
├── src/sgit/
│   ├── __init__.py
│   ├── __main__.py             # 入口：mcp.run()（stdio）
│   ├── config.py               # SGIT_ROOT / PROTECTED / 超时 / 截断 / GPG
│   ├── policy.py               # PR 规范：分支名、提交信息、路径、冲突标记
│   ├── repo.py                 # 路径解析 + 当前分支 / HEAD / ref 探测
│   ├── runner.py               # subprocess 执行层：env 清空、超时、stdin、截断
│   ├── format.py               # 输出整形、porcelain v2 / 冲突解析
│   ├── errors.py               # 错误归类与 hint
│   ├── server.py               # MCPServer 实例 + 唯一 sgit 工具 + 分发
│   └── ops/
│       ├── read.py             # 本地只读 + check
│       ├── write.py            # 本地写 + clone + rebase
│       └── net.py              # fetch / ls_remote / pull
└── tests/
    ├── conftest.py             # 临时目录 + 真实仓库 + 本地 bare 仓库当假远端
    ├── test_runner.py          # 截断、脱敏、超时、env 清空
    ├── test_policy.py          # 规范纯函数 + 硬拦截 + check / rebase
    ├── test_errors.py
    ├── test_ops.py
    └── test_net.py
```

## 六、工具接口

### 6.1 参数

| 参数 | 类型 | 说明 |
|---|---|---|
| `op` | str，必填 | 动作名，见 6.2 |
| `repo` | str? | 仓库路径（相对 SGIT_ROOT 或绝对），缺省为根 |
| `url` | str? | 远端地址（clone / ls_remote / remote_add / pull） |
| `dest` | str? | clone 目标目录；缺省由 git 从 url 推导 |
| `remote` | str="origin" | 远端名 |
| `paths` | list[str]? | 路径过滤，置于 `--` 之后 |
| `message` | str? | commit / stash / annotated tag 消息 |
| `ref` | str? | 提交、引用、基线（rebase / check） |
| `branch` | str? | 分支 / tag 名 |
| `start_point` | str? | 新建分支起点；给了即视为新建，会校验命名 |
| `mode` | `soft\|mixed\|hard` | reset 模式，默认 `mixed` |
| `staged` | bool=false | diff 看暂存区 / restore 只回退暂存区 |
| `stat` | bool=false | diff/show/log 输出 `--stat` |
| `limit` | int=20 | log / reflog 条数上限 |
| `max_chars` | int? | 覆盖本次返回体的字符上限 |
| `force` | bool=false | 各 op 的强制语义（branch -D、tag -f、clean -x、switch -C） |

v1 的 `no_verify` 已删除：规范工具不给自己留绕过钩子的后门。

### 6.2 op → git 命令映射

**本地只读（12）**

| op | 命令 | 备注 |
|---|---|---|
| `status` | `git status --porcelain=v2 --branch` | 解析分支、ahead/behind、暂存/未暂存/未跟踪分组 |
| `diff` | `git diff [--cached] [--stat] [ref] -- paths` | `staged` → `--cached` |
| `log` | `git log -n limit --date=short --pretty=format:'%h %ad %an%d %s'` | 空仓库特判 |
| `show` | `git show [--stat] ref` | ref 缺省 HEAD |
| `blame` | `git blame [ref] -- paths[0]` | 必须单个文件 |
| `ls_files` | `git ls-files -- paths` | 已跟踪文件 |
| `reflog` | `git reflog -n limit` | 误操作恢复 |
| `rev_parse` | `git rev-parse --verify ref` | ref 必填 |
| `remote_list` | `git remote -v` | — |
| `branch_list` | `git branch -vv` | 含 upstream 与 ahead/behind |
| `tag_list` | `git tag -n` | — |
| `check` | 组合只读探测 | 交回自检，见 4.4 |

**本地写 + clone（24）**

| op | 命令 | 备注 |
|---|---|---|
| `init` | `git init [-b branch]` | 允许在非仓库目录执行 |
| `clone` | `git clone url [dest]` | 正常 git 行为；无 `--depth` / `--branch` |
| `add` | `git add [-A] -- paths` | paths 缺省等价 `-A` |
| `rm` | `git rm -r -- paths` | 受限代理只能靠它删文件 |
| `mv` | `git mv paths[0] paths[1]` | — |
| `commit` | `git commit -F -` | 提交前跑规范校验；消息走 stdin |
| `branch_create` | `git branch [-f] branch [start_point]` | 校验命名 |
| `branch_delete` | `git branch -d\|-D branch` | `force` → `-D` |
| `switch` | `git switch [-c\|-C] branch [start_point]` | 新建时校验命名 |
| `restore` | `git restore [--staged] -- paths` | paths 必填 |
| `reset` | `git reset --mode ref` | 允许 `--hard` |
| `merge` | `git merge [-m message] ref` | 冲突返回清单 |
| `merge_abort` | `git merge --abort` | — |
| `rebase` | `git rebase ref` | 冲突返回清单；保持线性历史 |
| `rebase_abort` | `git rebase --abort` | — |
| `clean` | `git clean -fd [-x]` | `force` → 加 `-x` |
| `stash_save` | `git stash push [-m message] -- paths` | — |
| `stash_pop` | `git stash pop` | — |
| `stash_list` | `git stash list` | — |
| `stash_drop` | `git stash drop [ref]` | — |
| `tag_create` | `git tag [-f] [-a -F -] branch [ref]` | 有 message 才 `-a` |
| `tag_delete` | `git tag -d branch` | — |
| `remote_add` | `git remote add remote url` | 纯本地配置写 |
| `remote_remove` | `git remote remove remote` | — |

**网络（3）**

| op | 命令 | 备注 |
|---|---|---|
| `fetch` | `git fetch --prune remote [branch]` | 远端删除的分支会同步清理 |
| `ls_remote` | `git ls-remote --heads url\|remote` | 探测远端分支 |
| `pull` | `git pull --no-rebase --no-edit remote branch` | 冲突返回冲突文件清单 |

未知 op → `[error] unknown op` + 可用 op 列表（`push` 也在未知之列）。

## 七、执行层（runner）

### 7.1 固定参数

只做输出确定性，不承担安全策略：

```
git -C <repo> \
  -c color.ui=false -c core.quotepath=false -c core.pager=cat \
  -c advice.detachedHead=false -c gc.auto=0 -c maintenance.auto=false \
  -c pull.rebase=false -c protocol.ext.allow=never \
  [-c commit.gpgsign=false -c tag.gpgsign=false] \
  <子命令...>
```

### 7.2 启动时清空的环境变量

这些变量能把 git 指向别的仓库，必须清掉，命令才只作用于 `-C` 指定的目录：

`GIT_DIR`、`GIT_WORK_TREE`、`GIT_INDEX_FILE`、`GIT_OBJECT_DIRECTORY`、`GIT_ALTERNATE_OBJECT_DIRECTORIES`、`GIT_COMMON_DIR`、`GIT_CONFIG`、`GIT_CONFIG_GLOBAL`。

其余环境继承，因为网络要靠它们：`SSH_AUTH_SOCK`、credential helper、`http(s)_proxy`、`PATH`、`HOME`、`LC_*`。

### 7.3 明确不做的加固

| 项 | 为什么不加 |
|---|---|
| 禁用钩子（`core.hooksPath`） | 本地 AI 助手不通过钩子破坏本机环境；钩子本身就是项目约定的一部分 |
| 关 `fsmonitor` / `textconv` | 同上；它们只影响性能与展示 |
| 校验 `.git/config` 白名单 | agent 有文件写权限，能绕过；真正的边界是 OS 沙箱，不是 sgit |
| 位置白名单 | 明确决策：本地给 agent 自由度 |

### 7.4 其余加固

| 加固点 | 做法 |
|---|---|
| 非交互 | `GIT_TERMINAL_PROMPT=0`、`GIT_EDITOR=true`、`EDITOR/VISUAL=true`、`GIT_PAGER/PAGER=cat` |
| 签名阻塞 | 默认 `commit.gpgsign=false`/`tag.gpgsign=false`；`SGIT_GPG_SIGN=1` 放开 |
| 超时 | 本地 60s、网络 300s；超时 `SIGKILL` 整个进程组 |
| 编码 | `LC_ALL=C.UTF-8` + `core.quotepath=false` |
| 提交消息 | stdin `-F -`，不经 shell |
| 只读加锁 | 只读 op 追加 `GIT_OPTIONAL_LOCKS=0` |
| 输出截断 | 超 `max_chars` 保留头部并标注 |
| 凭据脱敏 | URL 中 `user:token@` → `***@` |
| 仓库回显 | 写操作首行带 `repo=<绝对路径>`：路径不设边界，至少让调用方看清动了哪个仓库 |

## 八、边界情况

| 情况 | 处理 |
|---|---|
| 目录不是仓库 | git 原生报错 + hint（可用 `op=init`） |
| 空仓库（无提交） | `log`/`show`/`rev_parse HEAD` 归为 `info` + 空仓库提示；首个提交豁免保护分支 |
| detached HEAD | `status` 标注；提交按规范拒绝 |
| merge / rebase / pull 冲突 | 非零退出时解析 `status --porcelain=v2` 的 `UU/AA/DD/AU/UA/DU/UD`，返回冲突文件清单 + 对应 `*_abort` 提示 |
| `index.lock` 残留 | 识别 stderr，提示"另一 git 进程占用" |
| 认证失败 | 识别 `Authentication failed` / `could not read Username` / `Permission denied (publickey)` |
| 网络不可达 | 识别 `Could not resolve host` / `Connection timed out` |
| 非 ASCII / 空格路径 | `--` 分隔 + `core.quotepath=false` |
| 缺 `user.name/email` | 识别 stderr 给明确提示 |
| 必填参数缺失 | 前置校验，不执行命令 |
| 多代理操作同一仓库 | 不做锁管理，靠 `index.lock` 提示引导；推荐每代理独立目录 |
| 大仓库输出过大 | `max_chars` 截断 + 缩小范围提示 |

## 九、验证

**自动化（`uv run pytest -q`，当前 74 项）**

- 规范纯函数：分支名四类拒绝、提交信息五类拒绝、敏感文件 / junk 目录 / 大文件、`.env.example` 放行。
- 硬拦截集成：保护分支提交被拒、坏消息被拒、`.env` 被拒、坏分支名新建被拒。
- `check`：干净分支通过、保护分支拒绝、空差异拒绝、merge commit 拒绝。
- `rebase`：重放后 `rev-list --merges` 为空，`check` 通过。
- 执行层：超时杀进程、截断、脱敏、`GIT_DIR` 被清空后仍作用于 `-C` 目录。
- 网络：`clone` 到指定目录 / 默认目录、`fetch`、`ls_remote`、`pull` 冲突清单；`push` 返回 unknown op。
- 本地闭环与边界：空仓库、detached HEAD、中文空格文件名、stash、reset --hard、clean -x。

**CI**：`.github/workflows/ci.yml` 跑 `uv sync --frozen` → `uv build` → `ruff check` → `mypy src` → `pytest`。

## 十、非目标与已知限制

**不做**

- `push`、PR 创建、CI 结果读取：发布权在人。
- cherry-pick、bisect、worktree、submodule 递归。
- 任意参数透传通道（会绕过 op 集合）。
- Streamable HTTP 传输。

**已知限制（接受）**

- agent 有文件写权限时，可以往 `.git/config` 写 `filter.*.clean` 之类，下一次 git 调用即执行代码。sgit 不拦，边界在 OS 沙箱。
- 全局 `~/.gitconfig` 的 `url.*.insteadOf`、`credential.helper` 仍生效，可能改变推送/拉取的实际地址。
- 规范只能校验格式（type 前缀、长度、空词），无法校验 subject 是否为英文、是否说清了改动。
- 同一目录并发操作仍靠 `index.lock` 报错提示，无串行化。

## 十一、假设

1. `mcp` 2.x 的 `MCPServer.run()` 默认 stdio。
2. `SGIT_ROOT` 默认取 server 进程 cwd；Trae 拉起 MCP 时在 `.trae/mcp.json` 显式指定。
3. 只读凭据由使用方在 GitHub 侧生成（read-only deploy key 或 fine-grained PAT 仅 Contents:Read），sgit 不管理凭据。

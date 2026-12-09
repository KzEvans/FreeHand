# Freehand Hybrid：Mac 本地工作台（v0.4 开发预览）

这条分支在 Freehand 原界面内按顺序提供 **Bot 聊天、Sessions（会话）、任务全景、资料库、成员**。Bot 聊天只有一个全局主 Bot；发起计划时才明确选择项目。会话仍是原版的独立会话；任务全景跨项目显示任务，并可点进项目看依赖和执行记录；资料库显示已登记的产物而不扫描磁盘；成员显示主 Bot 和各项目的可指派角色。Bot 与 Sessions 共用原版的消息样式和底部输入区，分别保留草稿。顶栏只显示当前区域；无需返回按钮，点侧栏即可切换。切换动效遵循系统的「减弱动态效果」设置。

## 启动

在信任的项目目录中，从源码执行：

~~~sh
uv sync --extra dev
uv run freehand web --hybrid
~~~

带此变更的 Electron 桌面版直接打开主 Bot，不需要手动连接服务或启用。它仍启动原有的本机 Freehand 后台执行进程，让关闭窗口后的任务可以继续，不依赖远端连接。普通 Web 若未使用 `--hybrid` 则仍保留本机显式启用开关。服务监听回环地址；不要公开、转发带令牌的链接。停止进程会请求停止正在执行的任务；休眠、重启或连接丢失后，不自动重复外部动作。数据库独立保存在 Freehand 主目录的 hybrid 子目录。

- 可以创建项目、任务和子任务，查看依赖、执行状态和记录。在导图中缩放、筛选或查看详情都不会调用模型。
- 运行按明确的任务和已验证的订阅路径选择。默认选项是 Claude Code / Opus 5.5；模型、思考档位、计费通道分开。手动锁定时不会自行换模型；自动模式只接受在本机记录有正向质量证据的候选。未配置或额度证据过期时会等待，不会转 API key、额外 credits 或自动开 Fast。
- 主 Bot 和拟定计划是两步。主 Bot 有自己的限量对话上下文；独立的项目讨论不会自动混入。规划单独选择项目和证据；浏览、刷新与切换入口不会调用模型。聊天不创建看板任务，也不执行工具。
- 从项目入口向主 bot 提交任务时，先用无工具的 Claude Code 生成短计划。可在提交时选择「展示后自动调度纯文本任务与已配置的只读工具流程」；未选则在计划可见后手动审阅。只有已展示且版本完全一致的计划才可自动分派。普通刷新、重启、浏览计划不会启动新任务。
- 任务依赖按已验收的上游结果推进，默认同一计划每次启动一个后台任务（可信配置可将 `max_plan_workers` 设为 1–3）；任务一完成仍须按证据验收。纯文本任务和已批准的只读工具流程可按依赖自动衔接。没有绑定工具流程的步骤、任意命令、浏览器点击或外部写操作仍恰当交给单独确认。范围变化须重新规划，拒绝和重试不会重复创建任务。
- 从任务详情可按精确基线建立独立 Git 工作树。它不会更改当前工作区、推送或合并。可登记明确选中的相对路径，记录文件的 SHA-256 并分页预览；原文件变更会使原引用不可用，需登记新版本。
- CLI 结束不等于验收。执行结果先保留为待核验，在实际检查后凭证据标记完成。中断后若上一次工具动作未核实，先确认目标状态再继续。
- 主 bot 与自动文字任务不借用其他后端的隐藏会话。可选用同项目的已登记产物；计划需要标出后续文字任务使用哪些材料。接力会再次核对内容指纹，版本不符或证据不全就等待；内容没变时复用本机限长节选缓存，不重提取文本。手动执行可显式复用同一任务上次选择的版本。外层注入字节、节选缓存命中和供应商用量分别记录，不能用本机缓存命中推算模型扣额。
- 只在你信任的目录内运行。Freehand 原生引擎不是沙箱；模型仍可能执行与当前账号权限相符的本地命令。不要将这台本地服务暴露给其他机器或在敏感工作目录中用未审查的指令调用模型。

## 本地订阅与能力验收

从原版 **设置 → 模型** 进入，或在主 Bot 点击 **模型设置**。原版 API 连接与官方 CLI 的本机检测是两个入口。Claude Code 只读取官方 CLI 的登录状态，不处理 Claude.ai 登录或凭据；请自行在官方 CLI 登录。Gemini 对应 Antigravity CLI，支持打开终端完成官方登录，实际执行仅限手动选定的任务。检测不会发送提示词。登录成功不等于验证了运行额度或额外费用；运行前仍走本机策略。参考 [Claude Code 认证与使用限制](https://code.claude.com/docs/en/legal-and-compliance) 和 [Antigravity CLI](https://antigravity.google/docs/cli/acp/)。

可传入受信任的本地 JSON：`uv run freehand web --hybrid --hybrid-config /absolute/path/to/hybrid.json`。这个文件是启动者的配置，不允许网页、任务提示或模型输出改写。从原界面直接启用时只读取本机 Freehand 主目录下的 `hybrid/settings.json`（若存在）；启用请求不接受自定义文件路径。不使用真实账户时请省略它，独立用离线测试验证。账号字段只用本地别名，不要放令牌或密码。

`runtimes` 是按 `claude`、`agy`、`native` 分组的对象；每个实际核验过的条目包含：

| 字段 | 含义 |
| --- | --- |
| `verified_subscription`, `verified_no_overage` | 启动者已确认实际使用订阅且不会自动消耗额外 credits；未知时不填写 true。Claude 和 Antigravity 还要通过本地运行时预检。 |
| `account`, `quota_pool`, `quota_unit` | 非秘密的账户、共享额度池标识符及供应商实际返回的单位。没有统一额度池。 |
| `model`, `models`, `efforts` | 已核实的默认模型、允许模型与思考档位。不拿其他认证方式的能力冒充。 |
| `windows`, `observations` | 适用窗口名和最近从供应商观察到的额度。每项有 window、remaining、observed_at、valid_until、reset_at（如有）、source；时间按 UTC Unix 秒。不要从 UI 用量价估算推导真实配额。 |
| `estimated_units` | 用同一实际单位给当前任务做的保守预留；只有 requests 单位有默认值 1。 |

如使用 Obsidian，可在本地配置设置 `obsidian_vault` 为已存在的 Vault 的绝对路径。内存模块只管理其专用目录，不访问其他笔记，也不接管原始运行状态。提供本机受限的查询、创建、版本检查和回退 API；已验收的任务可提议一条记忆，预览带来源、任务版本、基线与指纹。候选不会进入正常检索；只有审阅后才写入，冲突和未知写入结果停等。保留版本并可回滚。原始日志不会被后台自动提炼，候选和正文不会改写预算、权限或系统规则。使用可信本地设置 `"memory_maintenance":{"enabled":true,"max_daily_writes":3}` 可在验收时显式提交普通记忆／技能候选；只有当前验收版本可触发有限写入，默认关闭，不调用后台模型。

工具目录可通过 `uv run python -m freehand.hybrid.tools_bridge catalog` 查看；`help ego.snapshot` 只显示契约，不启动驱动。实际的驱动与浏览器能力须使用已存在的本地 CLI、明确的作用域和租约，不会安装或下载组件。Edge 可用同一桥接入口的 `edge-status`、`edge-review`、`edge-handoff`、`edge-accept` 核对指定扩展 ID、官方商店和专用 Profile；必须重新观察启用和功能证据，目录或点击本身不算安装成功。

验收真实 Claude Code、Antigravity 或 ChatGPT Business 时，每次先在相应官方界面确认账户、模型、额度窗口和付费设置，再以无副作用的单任务核对会话、实际路由和用量。Claude Fast 与 Google AI Credit Overages 分别在供应商侧确认；不应为了试跑而开启它们。示例和测试不提交任何订阅或账单凭据。

## 受限文字任务的跨订阅分派

默认保持 Claude。若要让计划中的文字任务按本机证据与额度选路，
在可信配置中加入 `"text_dispatch":{"runtimes":["claude","native"],"task_class":"text","min_quality":1,"effort":"high"}`。
候选模型须经本机验证其订阅、无额外付费、额度有效期和文字执行能力，并设置
`verified_text_only:true` 与所需任务类别的 `quality_by_task` 评分。固定角色的运行时、
模型或思考强度锁定不会被自动降级。没有合格路径就等待；不会因为失败再向另一账号重复提交。

Native 的 `account` 使用当前官方 ChatGPT 登录的本机绑定（非凭据）：
`uv run --no-sync python -c 'from freehand.hybrid.native import native_account_ref; print(native_account_ref())'`。
Native 必须选受支持的明确思考档位，走标准档并禁止工具。Antigravity 官方 CLI 没有可验证的零工具模式，
目前保留明确选择后启动的任务路径，不当作后台纯文本候选。三个运行时都不自动启用额外积分或付费 Fast。

## 自动工具流程

在可信的本机配置中，为确切项目登记有限步骤。浏览器里的 **新建工具流程** 直接生成待审计划，
不需要调用模型。规划 bot 也可选用当前项目预先登记的流程；它只接收流程 ID 和标题，不能构造参数、
更换目标或注册新工具。审阅界面列出工具和目标。批准或选择展示后调度时，版本指纹覆盖实际步骤、
目标范围和驱动文件身份。配置或驱动变化后，旧计划不能继续执行，须重新生成并审阅。

最小示例：先登记一个文件产物，从界面复制 ID，再填写根节点详情中的项目编号：

~~~json
{
  "workflows": {
    "check-source": {
      "project_id": "当前项目ID",
      "title": "核对引用文件版本",
      "steps": [
        {"tool": "artifact.recheck", "artifact_id": "已登记产物的64位十六进制ID"}
      ]
    }
  }
}
~~~

Desktop 可使用 `cua.status`、`cua.permissions`、`cua.windows`（后者需固定 app）；Ego 支持
`ego.snapshot`、`ego.screenshot`，必须固定 Profile、agent Space 和 Page。以本机配置
`"workflow_drivers":{"cua":"/absolute/path/cua-driver","ego":"/absolute/path/ego-browser"}`
显式启用已安装驱动。步骤写 `"scope":{"display":"main"}` 或
`"scope":{"profile":"profile-id","space":"approved-space","page":"p1"}`；`cua.windows` 另写
`"params":{"app":"Example App"}`。不自动打开登录页、授予系统权限或安装扩展，也不做任意网站的点击。

有写操作的流程必须在审阅界面明确批准，不能用「展示后直接调度」代替。
目前有两种界定清楚的动作：

- `output.write_text`：指定同项目已有的 `worktree_task_id`、`name` 和确切 `text`。
  只在该工作树的 `hybrid-output/` 里创建新的 .md/.txt/.csv/.json，并回读核对。
  不覆盖现有文件，不触碰源工作区，也不提交、合并或发布。
- `ego.local_button`：既有专用测试页必须是已明确批准的 `http://127.0.0.1:<端口>/`，
  标题为 `Freehand Hybrid Local Tool Fixture`。配置确切的 `origin`、`button_name`、
  `before_status`、`after_status`，浏览器目标仍绑定指定 Profile、Space、Page。
  只有按钮和前状态匹配才点击一次，随后独立检查同页后状态。不是面向任意真实网页的浏览器自动化。

成功的步骤逐条留下回执。仅当所有机械检查成功才自动解锁后续步骤；不会把截图或浏览器观察当成人工
认可、文献结论或安装成功。失败、目标被接管或证据过期会停在任务上。一旦写入或点击的执行已开始，原任务不会重放；
先检查回执和实际状态，再明确审阅新计划。只读步骤可由操作者发起重新观察。中断后先核对进程与落地证据再恢复。原始截图和快照留在本机，不会自动送给模型。

## 当前交付边界

这个分支可在本地试用，但不是整份规范的验收完成版。主 bot 默认走经过预检的 Claude Code 个人订阅路径；文字任务可在本机显式启用经过预检的 Native 路径；账户受组织策略管理、权限或额度不能核实时停止，不降低保护。长对话使用有界外层上下文而非无限供应商会话。工具自动编排限于已登记的观察、独立工作树输出和本地验收页操作，不运行任意工具链。后台模型提炼记忆和可选微信／手机入口不在本分支当前范围。付费或无法核实的 Fast 明确禁用。Cua/Ego 的契约、租约与接管单测不等于实测 Mac 原生弹窗或 Edge Profile，也不自动下载或安装驱动、扩展。不声称额度节省或真实账户已调用成功。

云端验证运行：

~~~sh
uv run pytest -q tests/test_hybrid_*.py
uv run pyflakes src tests .github/scripts
~~~

[本机验收清单](hybrid-acceptance.md) 定义三类场景、通过条件和应保留的证据。

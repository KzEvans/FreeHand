# Freehand Hybrid：Mac 本地工作台（预览）

这条开发分支在 Freehand 外层增加一个可选的项目工作台；原生命令行、Web、桌面入口和模型执行循环没有换成另一套实现。运行与真实订阅验收是两件事：能看到界面不意味着账户已连通。

## 启动

在信任的项目目录中，从源码执行：

~~~sh
uv sync --extra dev
uv run freehand web --hybrid
~~~

这是本机前台服务。它监听回环地址，使用 Freehand 自己的访问令牌。不要公开、转发带令牌的链接。停服务会请求正在执行的本进程任务停止；休眠、重启或连接丢失后，不自动重复未知的外部动作。数据库独立保存在 Freehand 主目录的 hybrid 子目录。

- 可以创建项目、任务和子任务，查看依赖、执行状态和记录。在导图中缩放、筛选或查看详情都不会调用模型。
- 运行按明确的任务和已验证的订阅路径选择。默认选项是 Claude Code / Opus 5.5；模型、思考档位、计费通道分开。手动锁定时不会自行换模型；自动模式只接受在本机记录有正向质量证据的候选。未配置或额度证据过期时会等待，不会转 API key、额外 credits 或自动开 Fast。
- CLI 结束不等于验收。执行结果先保留为待核验，在实际检查后凭证据标记完成。中断后若上一次工具动作未核实，先确认目标状态再继续。
- 只在你信任的目录内运行。Freehand 原生引擎不是沙箱；模型仍可能执行与当前账号权限相符的本地命令。不要将这台本地服务暴露给其他机器或在敏感工作目录中用未审查的指令调用模型。

## 本地订阅与能力验收

可传入受信任的本地 JSON：`uv run freehand web --hybrid --hybrid-config /absolute/path/to/hybrid.json`。这个文件是启动者的配置，不允许网页、任务提示或模型输出改写。不使用真实账户时请省略它，独立用离线测试验证。账号字段只用本地别名，不要放令牌或密码。

`runtimes` 是按 `claude`、`agy`、`native` 分组的对象；每个实际核验过的条目包含：

| 字段 | 含义 |
| --- | --- |
| `verified_subscription`, `verified_no_overage` | 启动者已确认实际使用订阅且不会自动消耗额外 credits；未知时不填写 true。Claude 和 Antigravity 还要通过本地运行时预检。 |
| `account`, `quota_pool`, `quota_unit` | 非秘密的账户、共享额度池标识符及供应商实际返回的单位。没有统一额度池。 |
| `model`, `models`, `efforts` | 已核实的默认模型、允许模型与思考档位。不拿其他认证方式的能力冒充。 |
| `windows`, `observations` | 适用窗口名和最近从供应商观察到的额度。每项有 window、remaining、observed_at、valid_until、reset_at（如有）、source；时间按 UTC Unix 秒。不要从 UI 用量价估算推导真实配额。 |
| `estimated_units` | 用同一实际单位给当前任务做的保守预留；只有 requests 单位有默认值 1。 |

如使用 Obsidian，可在本地配置设置 `obsidian_vault` 为已存在的 Vault 的绝对路径。内存模块只管理其专用目录，不访问其他笔记，也不接管原始运行状态。提供本机受限的查询、创建、版本检查和回退 API；这些能力不等于已实现自动记忆维护。

工具目录可通过 `uv run python -m freehand.hybrid.tools_bridge catalog` 查看；`help ego.snapshot` 只显示契约，不启动驱动。实际的驱动与浏览器能力须使用已存在的本地 CLI、明确的作用域和租约，不会安装或下载组件。

验收真实 Claude Code、Antigravity 或 ChatGPT Business 时，每次先在相应官方界面确认账户、模型、额度窗口和付费设置，再以无副作用的单任务核对会话、实际路由和用量。Claude Fast 与 Google AI Credit Overages 分别在供应商侧确认；不应为了试跑而开启它们。示例和测试不提交任何订阅或账单凭据。

## 当前交付边界

这个分支是 v0.4 的首个可审查工作台，不是整份规范的验收完成版。模块入口分别覆盖状态/会话、运行适配、额度、Obsidian 记忆、工具能力边界及任务图。运行时选择、检查点、独立验收与任务图已经串联；复杂任务由主 bot 自动拆解、长期角色分派、后台维护策略及三条真实使用场景还须在后续继续打通和验收。Cua/Ego 的 CLI 能力、租约与接管逻辑不等于验证过 Mac 原生弹窗或目标 Edge Profile，也不自动下载或安装驱动、扩展。微信/手机入口不包含在这个预览中。不声称额度节省，也不声称任何真实账号的调用成功。

云端验证运行：

~~~sh
uv run pytest -q tests/test_hybrid_*.py
uv run pyflakes src tests .github/scripts
~~~

待 Mac 现场验证：已明确 Topic 的调研报告和 PPT 大纲；指定仓库与等条件前后指标的小游戏修改；指定来源和 Profile 的 Edge 扩展状态与接管恢复。

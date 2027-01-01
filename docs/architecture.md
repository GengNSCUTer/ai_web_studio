# 系统架构

从一次“读项目资料并生成报告”的请求看，页面负责发起操作和显示进度，API 负责鉴权与持久化，Worker 负责执行。排错时先拿到会话、运行或作业 ID。一次 HTTP 请求结束后，这些记录仍能告诉你工作到了哪一步。

## 统一执行的设计取舍

对话、后台目标和日历计划都通过 ChatRun 创建新一轮工作。Agent Worker 负责领取和恢复。已有的固定步骤任务继续由同一 Worker 内的后台运行时处理。任务中心按来源关联查询，保留文件审批、旧任务回执和历史消息各自的主键。这样可以沿原记录核查既有权限与副作用。

设计参考 [DeepSeek Harness 的 dsh-v0.4.1-alpha.1](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.4.1-alpha.1)，本项目的执行主干采用 [LangGraph](../backend/app/services/agent_graph/agent_graph.py)。部署时无需安装 DSH。模型供应商在[适配服务](../backend/app/services/chat_provider_service.py)中接入。

审核流程参考同一版本的[主循环](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/README.md)、[工具调用](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/README.md)和[实验性自动审核](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/experimental/auto-review/README.md)。DSH 在执行前审核一组工具调用，整组均安全时默认可跳过审核。本项目借鉴按风险分配额外审核的做法，用于[只读知识库回答](chat.md#知识库回答如何核验)。工具的执行权限和审批照旧。未复制 DSH 源码或引入其运行时。

流式回答借鉴 DSH 的[结束事件约定](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/subsystems/llm-streaming.md#L311-L317)、[DeepSeek 事件转换](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-deepseek/src/translate.ts)与[空答处理](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/.agents/notes/archived/bug-fix/2026-07-24-empty-model-response-is-retryable.md)。本项目复用现有 Python SDK 和 HTTP 客户端。[适配器](../backend/app/services/provider_stream.py)一次生成只发一次请求，关闭 SDK 隐式重试。OpenAI 兼容端以 SDK 可见的唯一结束原因为准，SDK 自行消费传输结束标记。适配器保留同帧正文，等流结束后先报一次可用的用量，再报告正常结束或达到输出上限。缺少结束原因、结束后续写、意外工具调用或明确拒答均不能当作空答。

普通会话最终生成时，只有未产生正文或思考的正常空答，以及首帧前收到的 HTTP 429、500、503，才可能由 [Worker](../backend/app/services/chat_run_worker.py)在复核后补试一次。服务商禁止重试、指定等待超过 10 秒或等待值无法解析时放弃补试。支持秒和毫秒数值，不接受 HTTP 日期。未指定等待时，繁忙请求在半秒上下浮动 10%。

| 参考机制 | 云端实现和约束 |
| --- | --- |
| Agent Loop、Scope、Tools、Skills | 按账号和工作区筛选[可用工具](tools.md)，按需加载定义与技能。模型可以调整步骤。服务端独立核对范围、版本、预算和审批。 |
| Compaction、Spill、Session Reference | [上下文](chat.md)按完整轮次压缩，缺口显式保留。大结果按引用回读，读取时再检查权限。跨会话[长期记忆](memory.md)有单独的来源和审核规则。 |
| Approval、Session Projection、Deliverables | 将审批决定、运行事件和[实际交付](tools.md#查看成果和写回原件)分开保存。页面从快照和后续事件恢复进度，下载和写回各有凭据。 |
| Schedule、Subagent | [计划](assistant.md)每次触发都记录运行和计划时刻。[并行审阅](chat.md#什么时候使用并行分析)按父任务已有证据分派摘录，父任务停放并在恢复后复核来源。 |
| Team | [自主协作](chat.md#在工作区使用自主协作)由[父图](../backend/app/services/agent_team/runner.py)按依赖调度独立只读成员，共用父任务租约和预算。派发时记录各直接上游的任务、成员和尝试编号，按[完整依赖图](../backend/app/services/agent_team/board.py)复核，祖先换人或继续会使已完成的下游失效。[成员图](../backend/app/services/agent_team/session.py)按尝试保存当前决策、工具回执和工作进度。接管时重核授权及版本，延续已确认的步骤和通信。[停滞判断](../backend/app/services/planning_recovery.py)只为已扣费、仍有权限且成功返回新原文区间的成员读取抵扣停滞次数。重复覆盖同一版本区间、回执重放或仅换人不会增加恢复机会，截止时间和共享额度不变。已派发却缺少回执的请求标为中断，由父任务决定是否重派。父任务须复读原文后方可引用。 |

## 请求经过哪些进程

```mermaid
flowchart LR
    UI[浏览器] -->|请求与事件订阅| Web[Next.js]
    Web --> API[FastAPI]
    API --> DB[(PostgreSQL + pgvector)]
    Agent[agent-worker] <--> DB
    Agent --> Model[模型与授权工具]
    Agent --> Files[私有文件存储]
    Index[knowledge-worker] <--> DB
    Index <--> Queue[(Redis Stream)]
    Memory[memory-worker] <--> DB
    Summary[summary-worker] <--> DB
    Sandbox[sandbox-worker] <--> DB
    Sandbox --> OS[OpenSandbox]
```

图中箭头表示主要访问关系。浏览器收到的生成事件来自 API 对已提交数据的读取。沙箱按需部署，Web 进程不持有执行节点的容器管理权限。实际启动项看 [Supervisor 配置](../deploy/supervisord.conf)。

| 角色 | 负责什么 | 首先检查 |
| --- | --- | --- |
| 前端 | 页面、登录会话、代理请求与事件订阅 | [页面入口](../frontend/src/app/)、[服务端请求](../frontend/src/lib/server-backend.ts) |
| API | 身份、资源归属、配额、请求入库、事件与产物读取 | [路由注册](../backend/app/main.py)、[身份依赖](../backend/app/api/deps.py)、[资源限制](../backend/app/api/resource_limits.py) |
| `agent-worker` | 领取交互和后台运行，触发工作区计划。定期处理过期任务、事件及私有导出 | [调度循环](../backend/app/services/agent_worker.py) |
| `knowledge-worker` | 投递与消费索引作业，解析资料并激活索引 | [知识作业](../backend/app/services/knowledge_job_runtime.py) |
| `memory-worker` | 消费记忆候选任务，提取并校验可跨会话使用的内容 | [记忆任务](../backend/app/services/memory_candidate_runtime.py) |
| `summary-worker` | 为单个会话重建摘要并保存进度 | [摘要重建](../backend/app/services/summary_rebuild_worker.py) |
| `sandbox-worker` | 领取获准执行的任务，与隔离环境交换文件及回执 | [沙箱入口](../backend/scripts/run_sandbox_worker.py) |

## 对话和任务中心如何关联

登录后默认进入 `/chat`。新消息由 ChatRun 执行。`/tasks` 通过[工作区查询](../backend/app/api/routes/workspace_runs.py)读取 `GET /api/workspace/runs` 和 `GET /api/workspace/pending`。[查询服务](../backend/app/services/workspace_runs.py)逐个来源限定账号和工作区，再按更新时间、来源类型和 ID 合并分页。省略 `project_id` 查看全部授权记录，传 `none` 只看无工作区记录。后续请求保持相同筛选并携带 `next_cursor` 的值作为 `cursor`。

已明确关联 ChatRun 的 AgentRun 合并展示。其余运行保留各自的 `kind` 与 `id`。定位单次运行时同时传 `source=chat|agent|personal` 中的一种来源和 `run`。旧任务链接仍支持 `/tasks?run=…` 与 `/tasks?view=artifacts`。任务中心只读取摘要与引用。审批、取消和下载仍由各自的业务接口处理，读取列表不会触发执行。

## 交互、后台和计划如何调度

[运行服务](../backend/app/services/chat_run_service.py)把执行模式与来源分开记录。普通对话可以直接后台运行，也可以保留原运行 ID [转后台](chat.md#什么时候转后台)。[Agent Worker](../backend/app/services/agent_worker.py)按聊天并发配置领取交互任务，动态后台目标和原固定工具计划共用一个后台槽位。等待审批或沙箱回执时释放执行租约，恢复前核对回执、权限和剩余时间。

Auto 借鉴 DeepSeek Harness 的[目标轮次提醒](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/goal/goal-round-driver/src/prompt.ts)与[整份清单更新](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/subsystems/todo.md)。[目标核验](../backend/app/services/tools/agent_goals.py)每轮从[原任务和已审核的 Skill 条件](../backend/app/services/tools/task_spec.py)拆出可查证的步骤，按文件逐项核对，并用当前有效证据重算模型声明的条件。恢复后过期证据不再计入，待审批不算已写入。时间线的步骤只含类别与核验状态，最终仍以回答实际保留的证据为准。

规划器根据本轮缺口调整下一步，长清单优先展示待验项并保留总数。模型声明和失败回执都不能授权。Auto 按步骤保留有效证据，失败反馈仅含当前可见的工具标识、执行和质量状态、失败类别、建议动作及能否重试。外部错误原文、实参和调用 ID 不进入该反馈。下一次执行后替换旧反馈，恢复时沿用本次运行的调用账本。若模型提前结束，[执行循环](../backend/app/services/agent_graph/tool_rounds.py)会检查仍可核实的缺项。首次漏读可提示使用已获授权的只读文件工具。再次提示前要求取得进展且缺项严格减少。[进展判断](../backend/app/services/agent_graph/tool_progress.py)区分发现工具、取得新证据和重复空转，决定是否继续。实际时长、调用和规划额度见[工具预算](tools.md#选择模式与预算)。

Auto 将原始问题和预算内的会话历史交给模型。普通模式保留[地图追问改写](../backend/app/services/tools/query_rewriter.py)。[工具目录](../backend/app/services/tools/selector.py)先按权限、Skill 范围和用户禁令筛选。规划器按剩余上下文展开参数定义和摘要，优先保留点名和当前需要的工具，提示哪些文件已定位但尚未读取。模型可用 `discover` 指定可见工具，下一轮取得定义后再调用。排查漏选时，对照 [`schema_keys` 和 `summary_count`](tools.md#模型能看到哪些工具)。执行前仍要检查实际参数、[原任务范围](../backend/app/services/tools/action_guard.py)、数据外发限制与审批。

隔离评测可由受信任的 Python 宿主创建独立的 [ToolCatalog](../backend/app/services/tools/catalog.py) 和 [ToolAdapterRunner](../backend/app/services/tools/adapters.py)，用 `register` 注册工具定义与异步处理器，或用 `register_many` 一次注册同类型的一组定义。宿主须以关键字参数 `access` 明确传入 [HostAccess](../backend/app/services/tools/schemas.py) 枚举。仅审核过、无凭据、不会联网的低风险只读处理器可声明 `LOCAL_READ`。网络只读处理器使用 `NETWORK_READ`，须另有明确授权（如用户指定的 Skill 允许该工具），仍检查原文禁令与外发参数。宿主负责审核处理器实际行为，注册不会隔离 Python 代码。清单、账号 MCP、用户点名和模型都不能授予这一声明。整组校验通过才加入目录，不能覆盖已有标识或适配器。把同一目录和运行器交给 [ToolExecutor](../backend/app/services/tools/executor.py)，再将目录和执行器传给 [ExternalContextService](../backend/app/services/external_context_service.py)。[Auto 调用示例](../backend/tests/test_trusted_tool_adapters.py)覆盖从模型选取到证据返回的路径。处理器返回来源列表和元数据，沿用执行器的凭据、校验、脱敏和质量检查。

`observer` 只接收工具标识、状态和耗时。仅低风险只读扩展可用 `timeout_s` 设置单次超时，超时返回失败反馈，外层取消继续传播。`for_task` 为子任务复制定义并使用新事务，处理器和观察器由宿主共享，应避免捕获数据库会话。`unregister` 在当前实例按适配器类型移除整组，已创建的子任务保留各自的快照。手工注册仅在本进程内有效，Worker 重启或恢复检查点不会自动加载这些手工扩展。

**部署本地只读工具**。参考 DSH 的[工具注册说明](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/tools/README.zh.md#L70-L74)，服务端在每次创建目录时按部署配置注册工具。运维须先审核代码和依赖，插件拥有宿主进程权限，超时仅支持协作式取消。仅允许无网络、无凭据、无写入的低风险处理器。

1. 在 Web 和各 Worker 使用相同的[环境配置](../backend/.env.example)。`AIWS_TRUSTED_TOOL_PLUGINS` 留空时不扫描。设为 `statistics` 可启用随附的[描述统计](../backend/app/services/tools/statistics_plugin.py)。重启后开启工具，询问“请用 statistics.describe 计算 1、2、6 的平均数和中位数”，核对调用结果为 3 和 2。工作区可禁用，模型和用户只能选择授权范围内的工具，不能提供模块路径或安装代码。
2. 第三方包在 `pyproject.toml` 的 `[project.entry-points."aiws.tools"]` 中声明入口，例如 `sample = "my_package.tools:create_plugin"`。无参工厂返回 [TrustedToolPlugin](../backend/app/services/tools/trusted_plugins.py)，入口名、插件名和适配器名一致，限 64 位小写英文字母、数字或下划线，首位为字母。实现变化时更新版本号，例如 `1.0.1`。参照统计插件的封闭参数结构和异步处理器签名。将同一审核版本安装到各角色的 Python 环境，在白名单中用逗号分隔入口名。缺包、重名、定义无效或与已有工具冲突时，目录会拒绝加载。
3. 升级或回滚前先结束在途任务，统一切换到目标包和白名单并重启相关进程。停用时从白名单移除。恢复时重新核验插件名、版本、工具合同及当前授权，变更后不复用不匹配的旧结果。排查时可对照[发现、执行与接管测试](../backend/tests/test_trusted_tool_plugins.py)。

**部署生命周期插件**。在所有 [Chat Worker](../backend/app/services/chat_run_worker.py) 和[固定步骤后台 Worker](../backend/app/services/durable_tool_runtime.py) 的[环境配置](../backend/.env.example)中设置 `AIWS_TRUSTED_AGENT_PLUGINS=serial_tools,require_knowledge_review` 并重启。可以只选其中一项。默认留空，不扫描入口。插件拥有宿主进程权限，部署前须审核代码和依赖，禁止阻塞、访问凭据或自行发起请求。

- `serial_tools` 把工具波次并发上限降到 1，仍沿用原成员槽位和总调用额度。`require_knowledge_review` 禁用知识库回答仅检查引用的快速路径。即使普通聊天已获得完整证据，也要接受回答审核，可能增加模型请求。它不会启用知识库、变更选库或授予外发权限。
- 作用域从成功领取到本次执行退出，覆盖交互、后台聊天、定时跟进和固定步骤任务。独立的索引构建、定时调度、审批接口和脱离 Worker 的直接调用不在其中。固定步骤后台任务只观察自身的装配、执行、工具和提交等阶段。失败后的队列重排和租约清理由宿主负责。
- 例如普通聊天启用知识库审核时，`start` 后进入 `assemble`，其中 `memory` 与 `knowledge` 可交错，随后进入 `execution`。装配完成后依次经过 `answer_request`、`review`、`commit`，各阶段在退出时发出对应的 `_finish` 事件，最后发出 `finish`。召回阶段可能因未启用而立即返回。接管时起始事件为 `resume`。这些进程内通知不持久化，异常退出可能缺少结束通知，恢复判断仍以业务回执和[检查点布局](../backend/app/services/agent_graph/checkpoint_layout.py)为准。

1. 在 Python 包的 `[project.entry-points."aiws.agent_plugins"]` 声明入口，如 `sample = "my_package.policy:create_plugin"`。沿用上面的白名单命名规则，按逗号分隔的配置顺序加载。只接受运维指定的已安装入口。每次领取任务时调用无参工厂，返回 [AgentPlugin](../backend/app/services/agent_plugins.py)，包含同名标识、独立版本和同步回调。父任务、并发成员共用本次实例。本次执行结束时按逆序调用 `close()`，等待后重新领取会创建新实例。升级或停用前排空在途任务，行为变化须更新版本。首次执行前在租约锁内登记配置。接管时名称、顺序或版本变化即拒绝继续，缺失登记的旧任务只允许在无插件时恢复。工具授权和执行快照仍需核验。
2. `observe(event)` 可观察启动或恢复、成员、步骤、规划和上下文压缩、上下文读取、模型请求和结束、工具调用、观察、等待结果、回答复核及领取结束。事件只有阶段、父任务、成员或固定步骤后台角色、固定状态及计数。返回值忽略，异常隔离。每次执行团队节点会有一对 `team_start`、`team_finish`，计数为父图轮次。批次退出不代表所有成员都成功，须看任务板。旧 Worker 失去租约、提交被拒绝时，`commit_finish` 和领取的 `finish` 都报告 `interrupted`。是否取消或超时以持有租约的 Worker 提交的终态为准。实际工具调用报告 `tool_start` 与 `tool_finish`，成功复用工具回执仅报告 `tool_reused`。参见[进程中断测试](../backend/tests/test_chat_tool_recovery_postgres.py)。
3. `restrict(event, value)` 接收上一策略的结果。保留原值或进一步限制。`candidates` 缩小规划可见工具集合，`tool` 在主调用和备用调用执行前核对单项集合，返回空集拒绝执行。两处均使用 `frozenset`。要封禁某个工具，应同时限制这两处。`parallel` 和 `context_percent` 只能降低正整数上限，后者以 100 为起点，试排时可多次调用。`pre_step` 可拒绝进入下一步，`plan_retry`、`answer_retry`、`review_recovery` 可否决宿主允许的补试或恢复。`citation_only` 只能关闭仅检查引用的路径。策略应保持确定性，异常或越权会阻止相应操作。不能改写模型选择、实参、证据和审批结果，取消优先。接入与故障示例见[生命周期测试](../backend/tests/test_agent_plugins.py)。
4. `team` 可在 `plan` 隐藏分工入口，派发和接管时还要通过 `dispatch` 检查。`team_parallel` 单独降低并发成员数，最少为 1。尚未获槽的成员不会成为投递或等待目标。`resources` 收窄按需补查资源键的 `frozenset`，父任务和成员分别复核。此项只管补查及其委派，不影响用户选库后的初始检索。见[分工、接管与策略测试](../backend/tests/test_team_recovery.py)及[资源撤回测试](../backend/tests/test_team_context_reads.py)。

[自动工具规划](../backend/app/services/tools/agent_planning.py)借鉴 DSH 的[参数错误识别](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-deepseek/src/translate.ts#L92-L105)和[重试边界](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-retry/README.md)，复用[结构化解析](../backend/app/services/structured_output.py)校验完整 JSON。混杂说明、代码围栏、重复键或非有限数值都会使本次决策无效。原生函数调用必须各有唯一 ID，不能同时附带非空白正文。批次中任何一项不合规，整批都不执行。

Auto 父任务的规划请求按 [DSH 的步骤级补试原则](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/llm/llm-retry/README.zh.md#L50-L58)处理。具备运行账本和截止时间时，OpenAI 兼容接口明确返回 429、500 或 503 才可补试。原生调用、JSON 和各次格式纠正在同一轮共享一次繁忙补试，SDK 不再自行重试。团队成员和无持久化的调用不启用。可用 [`AUTO_PLANNER_BUSY_RETRY=false`](../backend/.env.example) 关闭。

[等待规则](../backend/app/services/provider_stream.py)遵守服务端禁重试信号和数字形式的 `Retry-After`、`retry-after-ms`。无法解析、超过 10 秒或剩余时间不足则放弃。等待前在同一事务预扣规划 Token 和适用的共享请求额度，写入带 `stage=planning` 和轮次的 `provider_retry`，不增加最终回答的 `model_attempts`。运行轨迹中的预留记录不能证明请求已发出或已计费。

[补试回执](../backend/app/services/planning_recovery.py)在预扣时写入 `scheduled` 和绝对到期时间。Worker 在等待中退出时，只有同一 Auto 规划检查点可接管这笔未发送的补试。新 Worker 只等剩余时间，按原窗口重建请求，不重复预扣额度。发送前在运行锁内复查租约、取消、截止时间、证据、授权和共享余额，并用既有带密钥的参数比对方式核对重建请求、模型端点、凭据和工具身份。只持久化比对结果。先提交 `started` 再发请求，之后即使结果未知也不重发。旧回执、账本缺失、格式纠正中断或范围变化均不能接管补试。见[接管及拒绝用例](../backend/tests/test_planning_recovery.py)和[团队共享额度测试](../backend/tests/test_agent_team.py)。

原生工具协议不受支持时可改用 JSON。后续校验进入更深一层才允许再次纠正，每次都重新核对权限、剩余额度和截止时间。同一阶段反复失败、校验退回前一阶段、明确拒答或过滤都停止纠正。[运行账本](../backend/app/services/chat_tool_runtime.py)随额度预留写入 `tool_agent_plan_repair`，只记录轮次、原因和状态。已安排后若中断，记录可能停在 `scheduled`。看到 `repaired` 表示计划已通过校验，工具是否执行成功仍需核对实际回执。

[计划接口](../backend/app/api/routes/workspace_schedules.py)限绑定账号，入口为 `/api/workspace/schedules`。`POST` 保存草稿，`GET` 分页读取。对具体计划调用 `confirm`、`pause`、`resume`、`cancel` 或 `run`，手动运行须传 `idempotency_key`。

[计划服务](../backend/app/services/schedule_service.py)只领取归属工作区调度的计划。确认后，同一计划使用独立会话，每次触发建立新的 ChatRun。登记 `schedule_id` 和 `scheduled_at`、创建消息与运行、推进下次时间在同一事务提交。数据库唯一约束阻止重复定时触发。手动运行使用请求键去重。计划状态与单次运行结果分别读取。

计划的调度归属由 `personal_tasks.scheduler` 决定。[交接命令](../backend/scripts/workspace_handoff.py)保留原任务 ID，记录移交前的状态、下次触发时间和专属会话。历史运行仍从原表读取。交接不会把旧授权变成工作区预授权。只有[完成盘点](../deploy/README.md#移交旧计划与回退)并停止旧领取后才可切换。

### 持续跟进如何结算

[持续跟进](assistant.md#持续跟进一项决定)沿用计划与 ChatRun。入队时每个运行记录当前条件版本。[检查上下文](../backend/app/services/followup_context.py)包含用户目标、本次获准资料和用户指定的上次判断。借鉴 [DeepSeek Harness 更新运行时上下文](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/core/agent-loop/README.md#L164)和 [Hermes 按任务加载偏好](https://github.com/NousResearch/hermes-agent/blob/fc21b1988dfb20325014cc473c25430d595da5c1/agent/prompt_builder.py#L271-L284)的思路，每轮在输入末尾给出完整的最新提醒条件，只有用户明确选用个人方法的计划才会附带该方法。自定义条件是默认偏好。用户明确增加可接受的情形时，原有或新增情形均可。明确替换要求时按新要求判断。未改动的限制仍有效。用户明示的例外无需资料再次证明意图，相关事实仍须由本轮原文支持。历史只取当前条件下仍有权查看的检查摘要，最多 3 条，每条最多 400 字。优先说明仍在暂缓或到期需复核的事实，余下名额按检查时间从近到远补齐。旧判断只供比较，不能作为本轮证据。[跟进说明](../backend/app/skill_manifests/followup/SKILL.md)改编自 [Hermes Agent 的监测和引用技能](../third_party/README.md#hermes-agent)，不授予工具权限。

公开检索单独使用公开主题，指定来源须取得正文。本地修订未变且无需复查时可跳过模型，仍须提交本次检查。模型与网络请求在事务锁外执行。

日期复核参考 [nanobot 的时区日历](https://github.com/HKUDS/nanobot/blob/e3cf538ef8ab996d72a9f4b6301eb07acf6450ec/nanobot/cron/service.py)和 [OpenClaw 的定期检查](https://github.com/openclaw/openclaw/blob/7f56e056b5e845f8154605af4c374d5aacc58c5a/docs/gateway/heartbeat.md)。只有显式启用 `followup_spec.calendar_review` 时，[检查上下文](../backend/app/services/followup_context.py)才按计划时区传入服务器检查时刻和当地日期。[结算](../backend/app/services/followup_service.py)将当地日期与本次修订一起保存，跨日不能复用快照。开始检查到结算之间跨过当地午夜时，本轮记为 `superseded`。原有触发日历和工具授权不变。

[Worker](../backend/app/services/chat_run_worker.py)在内存中合并候选片段，只接受正常结束的回答。支持时请求 JSON 输出，仍逐项检查字段、版本和引文。首答有可纠正的问题时，重新核对输入预算、租约、条件版本和资料授权，以原请求加固定错误提示再判断一次。修复不会重做检索，也不附带首答、异常原文或新工具。首次判断、修复和故障接管合计最多两次最终生成。模型截断、连接失败或取消不会触发格式修复。[用量记录](chat.md#跟进判断的请求与用量)单独标明每次判断。

[运行服务](../backend/app/services/chat_run_service.py)核对租约、停止状态和预算后，调用[跟进结算](../backend/app/services/followup_service.py)。在同一事务中依次锁定计划与跟进状态，复查版本、资料权限、来源与[原文引用](../backend/app/services/followup_decision.py)，合并重复事实。反馈也按计划、状态的顺序加锁，以当前版本检查并发冲突。每次反馈递增版本。修改条件、切换方法、暂停、恢复或停止会推进可用版本下界，跨版本的在途检查只有在中间每次变更都能追溯到本人的「有用」「已处理」或「暂缓」反馈时才能继续。过期结果记为 `superseded`，读取或判断不完整记为 `incomplete`，两者均不推进最近完整检查。运行失败或取消沿用 ChatRun 终态。

[Graphiti 用户报告](https://github.com/getzep/graphiti/issues/1956)中曾出现失效记录挤满固定候选窗口、漏掉当前事实的情况。本项目沿用 SQLAlchemy 分批回溯历史，无需图数据库。对象、版本、事实和适用条件精确匹配后，只有来源和方法仍可见的旧提醒（含已处理项）能阻止重复通知，已暂缓的建议到期后须凭本轮证据重新判断。

参考 [Nod 按事项暂缓的测试](https://github.com/n8n-io/nod/blob/a450386200a67dc7c6d8acdf76b8fbca89acd84c/evals/src/world/proactivity-stress.ts#L518-L528)，每张建议将期限保存在自己的反馈中，结算时按事实逐一排除重复项。计划的 `snooze_until` 只记录下一次需复核的时间。到期前开始的检查不能解除暂缓。到期后的完整检查只为实际纳入输入、来源仍可见且反馈版本和期限仍一致的建议记录内部复核运行编号。剩余建议按最早期限继续等待，旧卡始终退出待看区。

`quiet` 只记录状态，`prepare` 留作私有草稿，只有 `notify` 能进入[待看列表](../backend/app/services/followup_inbox.py)。专属会话只保留简短状态。查看历史时重新检查来源权限，失去权限后隐藏引文和建议。

### 个人方法的授权范围

[个人方法](assistant.md#从纠正中提炼个人方法)默认关闭。[方法服务](../backend/app/services/followup_learning.py)只接受同一工作区本人在不同检查中提交的有效纠正。预览在本地生成选项，用户也可自行概括共同条件。保存时复查来源，调用[私有发行](../backend/app/services/plugin_market.py)与[安装服务](../backend/app/services/plugin_service.py)，不启用方法。普通插件、会话自动匹配和其他项目均排除这些发行。

[反馈服务](../backend/app/services/followup_service.py)保留全部修改记录。每次检查只有版本号最高的纠正可供提炼，处理和暂缓不影响选择。保存新条件时选「仅用于本计划」仍会更新提醒条件，但该纠正不能用于个人方法，也不会退回旧版。后续检查完成后，旧纠正只能通过 `restrict` 收窄范围，服务端复制原纠正文字并追加仅限本计划的修订，保留当前条件。同一检查再次修改时，未指定范围则沿用上次选择。只改范围也会产生新版本。

方法按检查和纠正版本核权。改过的来源不会自动替换到已保存的方法中。原方法及其派生方法失效，相关旧建议从待看和检查上下文中移除，也不参与判重。用户仍可停用或撤回方法。[依赖核验](../backend/tests/test_followup_correction_versions.py)只放行全部来源有效的分支，缺失或循环依赖不影响其他分支。

用户单独确认后，[模型提炼](../backend/app/services/followup_suggestion.py)仅接收计划版本和所选纠正的引用。服务在调用前后复查归属、来源、条件、计划版本和模型配置，等待期间释放数据库事务。除固定提示外，本计划的聊天模型只收到所选条件原文，不带工具、方法、历史或标识。单次调用受上下文预算、输出上限与超时限制。服务按顺序核对逐字摘录并校验自定义条件，无法核实则不提供草稿。摘录匹配不保证语义一致，仍需用户核对、采用和保存。

自定义条件只存入发行记录的 `followup_sources.selection.user_condition`。固定的技能说明不包含用户输入，安装时另用现有版本校验机制锁定所选条件和来源。启用后，跟进模型在用户消息的 `method.user_condition` 中收到这段条件。方法不会附带历史纠正原文或来源标识，不会修改系统提示、工具权限和公开检索参数。禁止联网的条件与联网计划冲突时，服务拒绝启用或继续检查。

用户为某个计划确认使用后，计划和后续每次检查绑定安装版本。入队、生成和结算复查权限与来源，经[技能目录](../backend/app/services/skill_catalog.py)读取不带工具的说明，作为参考输入，当前要求优先。更新、回退或整项撤回时，服务核对受影响列表，按计划 ID 顺序加锁，在同一事务中解除选择并递增状态版本。关停学习或来源失效时，系统阻止旧方法继续生成，用户可主动停用。历史检查按当时版本逐层复查关联来源，停用后仍可回看已获授权内容，撤回或失权后隐藏派生建议。

## 主任务怎样委派资料分析

[按次启用并行分析](chat.md#什么时候使用并行分析)后，Agent Worker 先按原有流程准备工具结果和最终回答所需的证据。每个子任务只处理一份已选证据，最多三份，不能继续委派。父运行沿用已有的等待和唤醒机制，等待期间释放执行槽。预留一个交互槽，子任务在剩余槽位按全局和账号限额领取。从分派起，排队与调用合计最多 60 秒，并在父截止时间前至少 30 秒停止子任务。失去租约的子请求不会重发。恢复时读取已提交的子任务状态并复核来源。不会为子任务建立新会话或另起调度进程。

[子任务](../backend/app/services/branch_service.py)只返回可以核对的摘录。不能调用工具、申请审批、另行外发或生成长期记忆。主任务在本轮共享预算内按原有权限处理完整证据、决定如何回答，并负责唯一的正式交付。取消父任务会撤销子任务的执行资格，已经提交的外部操作仍须核对实际回执。

在任务中心打开父运行，页面通过 `GET /api/chat/runs/{run_id}/branches` 读取状态、共享预算、依据和产物引用。来源授权变化后重新核对可见范围。历史引用本身不授予下载权限。

## 旧历史与当前执行的边界

[账号权限](../backend/app/api/personal_access.py)保护[历史接口](../backend/app/api/routes/personal.py)，只有绑定账号能读取原线程、结果与授权并撤销旧授权。[续聊](../backend/app/services/personal_threads.py)将可导入轮次映射到普通会话，保留来源与缺口。导入历史不会触发旧工具、恢复旧授权或自动提取记忆。

新执行统一由 Agent Worker 领取。旧计划经[交接](../deploy/README.md#移交旧计划与回退)后才能进入工作区调度。旧网关、独立个人 Worker、飞书投递和工具回调均已退役。授权和写入按[当前工具策略](tools.md)检查。

## 统一对话如何留下可核验的结果

1. **接收。** [聊天路由](../backend/app/api/routes/chat_runs.py)接收请求。[ChatRunService](../backend/app/services/chat_run_service.py)检查会话、幂等与运行条件。重复提交前先按返回的 Run ID 找原任务，避免把网络重试变成新一轮问答。
2. **组装。** [聊天执行器](../backend/app/services/chat_execution_service.py)结合当轮输入、允许使用的历史、记忆和资料构造上下文。资料刚上传时先确认[知识库](knowledge.md)已激活可读索引。问“为什么没用上”时要区分未召回、无权限和预算裁剪。
3. **调用。** 需要工具时，[Agent 图](../backend/app/services/agent_graph/agent_graph.py)安排规划、依赖就绪的调用和后续判断。[调用运行时](../backend/app/services/tool_invocation_runtime.py)记录回执。需等待审批或执行结果时，聊天可进入 `waiting_tool`，由原任务恢复。普通问答可以直接生成。
4. **交付。** [聊天 Worker](../backend/app/services/chat_run_worker.py)持续核对租约并保存输出。页面重连可继续读取事件。对话和任务详情共用[交付记录](../backend/app/services/artifact_receipts.py)。生成的文件有独立下载权限，写入工作区还要核对目标版本和授权。验收报告时实际下载检查正文、格式和出处。

## 恢复时以什么为准

| 问题 | 检查对象 | 不能由此推断的事情 |
| --- | --- | --- |
| 用户看到哪条回复？ | [ChatRun 和事件](../backend/app/models/chat_run.py)、[消息](../backend/app/models/message.py) | 页面断线不能证明任务已停止，事件重放也无法续写中断的模型连接 |
| 哪一步可以继续？ | [图检查点](../backend/app/services/chat_tool_checkpoint.py)、[后台检查点](../backend/app/services/durable_checkpoint_service.py) | 保存了调用计划不能证明外部动作已完成 |
| 哪个调用已经执行？ | [运行、审批和文件修订](../backend/app/models/agent_runtime.py)、[结果存储](../backend/app/services/langgraph_store.py) | 工具执行成功不保证资料充分，也不自动授予下一步写入权 |
| 文件还可用吗？ | [产物存储](../backend/app/services/agent_artifact_store.py)、[下载路由](../backend/app/api/routes/artifacts.py) | 历史消息里的文件名不能证明文件仍存在或当前用户能下载 |

业务数据库保存身份、所有权、审批和版本。图检查点用于恢复编排进度。恢复时仍需重新验证权限、版本与执行者租约。外部服务收到请求后，本地事务回滚无法撤回对方的操作。遇到结果不明的调用，先核对回执和目标系统，再决定是否重试。

## 数据边界

- **项目与会话。** 服务端按当前用户检查资源归属。跨项目复用资料、记忆或产物前要重新校验范围。分享需要格外留意，[公开读取](../backend/app/services/share_service.py)会按令牌、撤销状态和到期时间检查后读取会话当前消息。
- **摘要与记忆。** 摘要帮助恢复同一会话的早期内容。[长期记忆](memory.md)另有来源、范围和启用状态。修改一处时需检查相应的失效路径。
- **配置与数据。** [配置定义](../backend/app/core/config.py)描述进程级参数，用户选择的模型和凭据还受个人设置影响。迁移由部署流程显式执行，[启动检查](../backend/app/core/startup.py)校验数据库版本。恢复需要同时考虑数据库、文件和索引的时间点。

## 服务在线却没有结果

1. 先看 `GET /health/live`，再看 `GET /health/ready` 中 PostgreSQL 和 Redis 的结果。前者只检查 API 是否能响应。
2. `GET /health/workers` 检查聊天与后台任务心跳。两个字段可由同一个 `agent-worker` 满足。知识、记忆、摘要和沙箱任务要另外核对进程、对应作业和日志。详见[探针定义](../backend/app/services/health_service.py)。
3. 对排队任务查领取进度，对等待任务查审批和执行回执，对已结束任务查[事件与上下文](chat.md)或[工具和交付](tools.md)。需要重启或恢复时遵循[部署手册](../deploy/README.md)。

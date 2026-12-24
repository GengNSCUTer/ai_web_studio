---
goal: 'AI Web Studio 云端 AI 工作空间合并与 Agent Harness 改造方案'
version: '1.1'
date_created: 2026-12-22
last_updated: 2026-12-24
owner: 'AI Web Studio 维护者'
status: 'Completed'
tags: [architecture, workspace, agent, harness, migration]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

**AI Web Studio 云端 AI 工作空间合并与 Agent Harness 改造方案**

本文归档分阶段实施依据。完成标记对应代码和功能验收。真实模型验收限于单次计划，未重跑完整的 200 题在线评测，不能由此推断整体质量、速度或费用变化。以 [`422ed0f`](https://github.com/GengNSCUTer/ai_web_studio/tree/422ed0fd8e7a6be87472b72d70e3d32013a0d824) 为审查起点。第 1.2 节链接指向改造前的代码。已退役的安全修复及测试指向过渡版 `8cf9865`，保留原测试语义。各阶段的回退选项只适用于对应版本。当前回退请使用[部署手册](../deploy/README.md#移交旧计划与回退)。各版本的使用与部署方式见同版本的[系统架构](../docs/architecture.md)和[工作区计划与旧助手迁移](../docs/assistant.md)。

**产品决定**　以工作区组织资料，以一个对话入口交代工作，以任务中心跟踪执行、批准操作和领取成果。普通聊天可以不选工作区。后台任务在浏览器关闭后继续，其他设备登录同一账号后可以接着查看。

**技术决定**　沿用 Next.js、FastAPI、PostgreSQL、pgvector、Redis 和 OpenSandbox。以原聊天的 Agent Worker 和 LangGraph 为执行主干，逐步接收个人助手的计划、授权和交付能力。以 DeepSeek Harness（DSH）为架构参考。Windows 桌面产品、引入 DSH 运行时和新增飞书接入均不在本方案内。

**实施顺序**　先修正影响信任的行为，再合并入口、运行和调度。补齐上下文、工具和交付能力后，验证替代路径，最后退出 OpenClaw。并行子任务单独验收。每个阶段可以独立发布和回退。

| 阶段 | 用户能感知的变化 | 验收 |
| --- | --- | --- |
| [1 · 安全与证据](#implementation-phase-1) | 审批内容与执行一致，摘录有边界 | TEST-001 至 003 |
| [2 · 产品合并](#implementation-phase-2) | 一个对话入口，一处查历史、任务、审批和成果 | TEST-004 至 005 |
| [3 · 运行与调度](#implementation-phase-3) | 同一目标可以立即做、后台做或周期执行 | TEST-006 至 008 |
| [4 · 上下文、记忆和成果](#implementation-phase-4) | 长任务能找回依据，用户能控制记忆 | TEST-009 至 011 |
| [5 · 工具、技能与规划](#implementation-phase-5) | 安装后按需发现工具，按目标调整步骤 | TEST-012 至 014 |
| [6 · 完成切换](#implementation-phase-6) | 停用旧网关后仍能查历史、继续计划、下载成果 | TEST-015 至 016 |
| [7 · 按需委派](#implementation-phase-7) | 复杂研究可并行，失败分支可追溯 | TEST-017 |

## 1. Requirements & Constraints

### 1.1 产品边界与一条贯穿验收的用户旅程

- **REQ-001**: 保留多账号、原有模型选择、项目隔离和无项目聊天。将现有 Project 显示为「工作区」。同一会话只属于一个账号和一个可空工作区，切换工作区另开会话。
- **REQ-002**: 统一呈现工作区、对话、知识、任务和成果。知识库、文件、记忆、工具市场、设置保留各自的管理页面。任务中心承接待审批、运行中、计划、历史和成果，通知可回到原对话。
- **REQ-003**: 每次用户消息或计划触发都可追踪到一次运行。页面断开、Worker 重启、重复提交、重复点击批准均不得造成重复正式写入。对结果不明的外部操作先核对回执。
- **SEC-001**: 保持账号、项目、工具开关、文件范围、敏感内容过滤、版本和沙箱约束。原有本人专属的计划、历史和预授权仍限本人。普通账号合并界面后权限不扩大。
- **SEC-002**: 权限由服务端判定。网页、文件、模型输出、记忆与 Skill 不授予权限。审批只在登录后的 Web 完成。公开联网按项目显式启用，敏感数据不得进入搜索词，外发另行授权。禁止宿主命令兜底和 Web 进程访问 Docker Socket。
- **CON-001**: 旧会话深链接、历史审批、修订、下载、分享和已排队作业继续可追溯。扩展表结构先于切流。一次运行从创建到结束由同一执行路径拥有。
- **GUD-001**: 可复用的业务经验放在 Skill，服务端负责授权、预算、参数、回执与交付校验。新增普通只读工具不应修改主循环。
- **PAT-001**: 每阶段先用既有组件证明一条真实业务路径。新旧实现并存时，只允许离线回放已有观察值，禁止双跑外部操作。

**贯穿案例**　用户在「Agent 研究」工作区输入「每周一上午九点比较我选的资料和公开发布记录，生成带引用的报告。覆盖原件前让我确认」。

1. 页面展示时区、输入范围、联网权限、交付目标和下一次触发时间。用户确认计划，可先立即试跑。
2. 后台按本次目标选择读取、检索和验证方法。摘录不全时列出缺口。报告草稿可以下载，正式文件保持原样。
3. 用户关闭页面，稍后从任务中心查看来源、待批准的差异和目标版本。目标已变则重新预览。
4. 写入成功后从下载路径回读，任务和对话指向同一份回执。下次运行仅引用上次确实成功的交付，失败原因仍可查。

**页面布局**　左侧放工作区、会话、任务中心及管理入口。中间只保留一套对话流，文件、知识库、工具和计划跟随当前输入选择。右侧按需展示进度、来源、上下文用量与成果，手机端使用抽屉。计划触发、批准写入、文件下载各有明确的成功反馈。界面只展示公开步骤和执行事实，隐藏内部推理及凭据。

### 1.2 改造前的证据与取舍

| 源码观察 | 用户影响 | 对应改造 |
| --- | --- | --- |
| [首页](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/frontend/src/app/page.tsx)按本人绑定分流，[助手](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/frontend/src/components/assistant/assistant.tsx)另列智能问答与原工作台 | 同一个问题有两个入口，历史分散 | 合并导航和历史读取，新消息走原聊天 |
| [助手事件](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/api/routes/personal.py)只返回刷新 ID，页面发现变化后重新拉取消息、任务和收件箱 | 历史越多，同步成本越高 | 复用[聊天 SSE](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/api/routes/chat_runs.py)和按运行的有序事件 |
| [个人 Worker](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/services/personal_worker.py)用单个 current 等待网关，每轮注入最近 10 轮、每段 3,000 字符及最近 5 条技能 | 长研究阻塞后续请求，早期约束丢失，技能可能无关 | 独立执行槽、按 Token 分配、按任务选 Skill |
| [个人工具](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/services/personal_tools.py)按子串读记忆，网页限指定 URL，报告限已有 Markdown。[工具桥](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/integrations/openclaw/bridge/index.js)固定 7 组动作 | 既有混合检索、[38 个内置工具定义](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/tool_manifests/default_tools.json)和动态 MCP 能力覆盖不一致 | 共用检索服务、目录和安装范围。定义数不代表启用数 |
| [桥接服务](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/services/personal_bridge.py)将调用与结果写回整份 run.calls，并按返回正文比较变化 | 大结果反复写入，截断后可能误判无变化 | 独立产物、来源覆盖范围、按需回读 |
| [聊天图](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/backend/app/services/agent_graph/agent_graph.py)已有动态规划和等待恢复，[已有后台交接](https://github.com/GengNSCUTer/ai_web_studio/blob/422ed0fd8e7a6be87472b72d70e3d32013a0d824/docs/tools.md#后台固定计划)只接收低风险只读计划 | 直接复用固定后台接口无法安全承接日报写入 | 复用图与租约，分开动态目标和旧计划的恢复协议 |

### 1.3 参考 DeepSeek Harness 的方法

对照官方 `dsh-v0.3.0-rc.4` 的模块说明与接口。表中左列指向具体版本，右列是本项目的设计判断。未做跨框架性能或模型效果排名。

| 官方机制 | 在本项目如何落地 | 云端需要额外保留的约束 |
| --- | --- | --- |
| [Agent Loop][loop] 组织轮次与步骤 | 复用 LangGraph 的规划、执行、观察、等待与结束节点 | 运行版本、租约和不可重复的副作用 |
| [Scope][scope] 与 [Tools][tools] 分层注册和限制继承 | 为每次运行生成经授权的工具视图，调用前再核对 | DSH 注册作用域解决可见性，账号与项目所有权仍逐次查库 |
| [Skills][skills] 分离摘要、候选与完整定义 | 市场提供摘要，选中后加载发行说明及必要资源 | 区分安装、启用和实际授权，撤回后立即失效 |
| [Compaction][compact] 记录压缩范围与结果，[Spill][spill] 返回大结果定位信息 | 按完整轮次摘要，大结果仅给摘要、引用、可读范围 | 定位符不等于下载权限，读取时复核归属与版本 |
| [Session Reference][reference] 按需准备跨会话引用 | 显式选中历史片段再引用，复用现有长期记忆服务 | 禁止将当前账号全部历史自动拼入提示 |
| [Approval][approval] 用独立标识关联申请与决定 | 审批显示服务端生成的执行预览，执行前再校验 | 决定、实际执行、交付回执分别记录 |
| [Session Projection][projection] 从已提交事件形成视图 | 聊天和任务页读取同一运行快照，再接增量事件 | 重放事件仅刷新界面，不能重放业务动作 |
| [Schedule][schedule] 区分计划、触发和投递记录 | 一条计划对应多次独立运行，分别记录触发与结果 | 入队成功、任务成功、外发成功分别判定 |
| [Deliverables][delivery] 区分呈现文件与工作目录变化 | 下载附件与正式文件修订分别展示 | 正式写回继续检查目标版本并回读原件 |
| [Subagent][subagent] 维护父子关系、通信和结果 | 父运行有权取消后代，子运行返回证据与产物引用 | 共享总预算，子任务权限只能缩小 |

### 1.4 目标架构与数据边界

```mermaid
flowchart TB
    UI["统一对话与任务中心"] --> API["FastAPI 鉴权、归属、请求去重"]
    API --> Chat["ChatRun 与消息"]
    Schedule["已确认的计划"] --> Chat
    Chat --> Worker["Agent Worker 交互槽与后台槽"]
    Worker --> Graph["LangGraph 通用执行循环"]
    Graph --> Context["上下文、记忆、知识库"]
    Graph --> Model["现有模型适配器"]
    Graph --> Tools["作用域内的工具与 Skill"]
    Tools --> Policy["参数、数据边界、授权与审批"]
    Policy --> Execute["工具执行器与 OpenSandbox"]
    Execute --> Graph
    Graph --> Store["运行事件、回执、成果和修订"]
    Store --> UI
```

**统一执行入口、调度职责和可见状态。** 保留现有数据的业务含义，避免再建运行表和检查点。下列为拟增加的接口及迁移约定。

| 对象 | 权威记录与写入路径 | 读取和兼容 |
| --- | --- | --- |
| 新对话、动态后台目标 | 复用 `POST /api/chat/runs`、`ChatRunService.create`、`ChatRunEvent`。新增可选 `execution_mode`，默认 interactive，另支持 background | 统一读模型 `RunView` 用 `kind + id` 定位，返回来源、会话、项目、状态、等待原因、成果引用和最近事件序号 |
| 定时计划 | 复用 PersonalTask 的日历字段和归属，抽出计划服务。新增 `schedule_id` 与 `scheduled_at` 的触发关联，数据库唯一约束消除并发重复领取 | 首次确认时创建专属会话并保留来源会话引用，以后每次触发在专属会话创建 ChatRun。计划状态与本次运行状态分开 |
| 旧 AgentRun | 继续承载文件审批和已签名的固定计划。保留原检查点和重放限制 | 已关联的审批按业务引用挂到主运行，独立任务单列。不会将旧计划升级为可写的自由规划 |
| 旧 PersonalRun | 沿用旧处理器直到终态，既有记录只读保留 | 用 `owner + thread_id` 映射历史，继续对话时仅一次建立新会话关联，不复制工具参数、凭据或运行中操作 |
| 审批、授权、沙箱 | 复用 AgentApproval、PersonalGrant 和 SandboxJob 的业务服务，兼容读取 PersonalInbox | 统一待办展示来源类型及 ID，决定交给对应服务。授权按原任务和资源核对，跨任务不继承 |
| 成果与文件 | 复用 AgentArtifactStore、项目文件修订及私有下载服务 | 按用户、项目、运行和当前来源授权读回，列表只返回已脱敏摘要 |

任务中心新增只读 `GET /api/workspace/runs`、`GET /api/workspace/pending`，按所属用户、可选项目与游标分页。列表按更新时间和稳定标识排序。详情、审批、取消和下载沿用来源接口，服务端再次校验归属。旧对话结束后，续聊时以原消息顺序生成可查来源的历史引用，缺失内容提示用户。导入行为不触发自动记忆或模型请求。

运行展示为排队、运行、等待审批、等待工具、取消中或终态。保留原始失败、过期、中断和待核对原因。计划暂停阻止新触发，取消运行中止后续调用。已提交外部请求必须单独核对。交付完整性用完整、部分、未交付或待核对单列。已生成草稿不能替代正式修订。

## 2. Implementation Steps

阶段依次推进。表内任务无额外依赖时可并行，注明前置任务的按顺序执行。每次验收后只更新对应任务的完成标记、日期及证据链接。阶段结束后，将生效的行为合并回第 8 节对应手册。退役源码前把本方案中对应的相对链接改为审查提交的永久链接。全部完成后将长期决策并回架构文档，清理导航与本方案。

### Implementation Phase 1

- **GOAL-001**: 修复当前执行链路中三处会影响权限与报告可信度的问题。先在隔离环境复现，TEST-001 至 003 全部通过后再合并入口。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-001 | 在 [task_action](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/app/services/personal_bridge.py) 收紧任务控制。普通运行禁止暂停其他任务，包括同项目和未选项目的情况。本人在 Web 直接操作继续走 control，明确的本人渠道请求按原身份校验。 | [✅](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/tests/test_personal_task_control.py) | 2026-12-24 |
| TASK-002 | 让 [fetch](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/app/services/personal_tools.py) 保留[结果映射器](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/app/services/tools/public_research.py)的截断信息。compare_source 和 sources_ready 区分完整、节选和未知。只有两次覆盖完整才标记全文未变化，未知时只报告可见差异。要求全文的任务必须补读或标记部分交付。 | [✅](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/tests/test_personal_evidence.py) | 2026-12-24 |
| TASK-003 | 在 [dispatch 与 decide](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/app/services/personal_bridge.py) 接入 [SandboxService.submit_execution / confirm](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/app/services/sandbox_service.py)。单次审批前生成真实预览，绑定 job、代码或发行版、输入修订、镜像和配额。批准只确认原预览，过期或变化重新申请，拒绝后作业不得入队。 | [✅](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/tests/test_personal_sandbox.py) | 2026-12-24 |

**回退**　保留安全修正。若预览无法恢复，停用相关写操作，仍允许只读查阅和下载已有产物。

### Implementation Phase 2

- **GOAL-002**: 合并对话入口和任务中心，现有部署继续处理存量任务。以 TEST-004、005 验收。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-004 | 在 `backend/app/api/routes/workspace_runs.py` 实现第 1.4 节两个查询。按用户过滤后才合并分页，分别映射 ChatRun、AgentRun、PersonalRun、审批及成果。以关联键消除重复，不通过标题合并。 | [✅](../backend/tests/test_workspace_runs.py) | 2026-12-24 |
| TASK-005 | 将[首页](../frontend/src/app/page.tsx)登录后的默认入口收敛到 [ChatPage](../frontend/src/app/chat/page.tsx)。[ChatApp](../frontend/src/components/chat-app.tsx)内提供无项目聊天、工作区选择、历史和续聊。保留未登录界面、旧对话直链及分享入口，原工作台链接导向合并后的导航。依赖 TASK-004。 | [✅](../frontend/src/app/chat/page.tsx) | 2026-12-24 |
| TASK-006 | [任务页](../frontend/src/app/tasks/page.tsx)与 [TaskDashboard](../frontend/src/components/task-dashboard.tsx)接收原计划、收件箱、授权、文档任务和成果入口。保留 `?run=` 与 `?view=artifacts`，新增来源参数区分同名 ID。待审批展开原始预览，旧任务继续走原动作接口。依赖 TASK-004。 | [✅](../frontend/tests/workspace.test.mjs) | 2026-12-24 |
| TASK-007 | 在 [personal.py](../backend/app/api/routes/personal.py) 为旧线程增加分页与续聊映射。并发续聊返回同一个新会话。普通账号永远看不到绑定账号的线程及计数。依赖 TASK-005。 | [✅](../backend/tests/test_personal_threads.py) | 2026-12-24 |

**回退**　保留原入口开关至阶段 6。回退导航不撤销已创建的新会话，仍可通过原聊天访问。

### Implementation Phase 3

- **GOAL-003**: 新交互和后台目标复用同一运行与事件路径，计划触发不会重复执行。先用内部测试账号和合成任务验证 TEST-006 至 008，阶段 5 完成前旧计划仍由原入口负责。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-008 | 扩展 [ChatRunService.create / claim_next](../backend/app/services/chat_run_service.py) 支持执行模式、来源与计划引用。复用用户请求键去重。后台目标经服务端确认后创建，同一会话按顺序执行。在当前对话点「转后台」仅改变展示与通知，保留原执行租约和截止时间，下一次领取时再分配后台槽，已结束的运行另建后续请求，禁止复制并重放已执行动作。 | [✅](../backend/tests/test_chat_background.py) | 2026-12-24 |
| TASK-009 | 从 [schedule_due](../backend/app/services/schedule_service.py) 和 [occurrence](../backend/app/services/schedule_calendar.py) 提取计划服务。增加单一调度归属字段，旧值默认归原 Worker。[ChatApp](../frontend/src/components/chat-app.tsx) 允许把目标存为草稿，展示来源、交付和日历，经本人确认后生效。新调度器在同一事务领取计划、登记触发、创建消息和运行、推进下次时间。错过多次合并最近一次，在途时不重叠。手动触发按请求键去重且不改日历。依赖 TASK-008。 | [✅](../backend/tests/test_workspace_schedules.py) | 2026-12-24 |
| TASK-010 | 在 [AgentWorker.run_forever](../backend/app/services/agent_worker.py) 中分离交互和后台领取，复用现有聊天并发配置，动态后台与旧固定任务先共享一个后台槽。等待审批或沙箱时由 [park_for_tools](../backend/app/services/chat_run_service.py) 释放租约，按业务回执恢复。依赖 TASK-008。 | [✅](../backend/tests/test_chat_runs_postgres.py) | 2026-12-24 |
| TASK-011 | 扩展 [ChatRunEvent 和聊天 SSE](../backend/app/api/routes/chat_runs.py) 展示已提交的步骤、等待、审批、用量和成果。按 run_id 与 sequence 续传和去重，游标早于保留范围时先取快照。旧记录按需刷新，移除新会话的全量消息轮询。依赖 TASK-008。 | [✅](../frontend/tests/chat-run-events.test.mjs) | 2026-12-24 |

**回退**　停止向新调度器分配计划，已经领取的运行保持归属。核对触发时间和回执后，仅把尚未触发的兼容计划交还原调度器。

### Implementation Phase 4

- **GOAL-004**: 在同一执行主干上接通长上下文、长期记忆和私有成果。以 TEST-009 至 011 验收。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-012 | 在 [ChatContextAssemblyService.assemble / govern_prompt](../backend/app/services/chat_context_assembly_service.py) 统一规划与回答的预算输入，复用 [ContextGovernanceService](../backend/app/services/context_governance_service.py)。保留系统限制、当前目标、待处理动作与最新回执，按可用窗口分配资料、记忆和完整历史轮次。记录裁剪范围、摘要覆盖和缺口。 | [✅](../backend/tests/test_chat_runs.py) | 2026-12-24 |
| TASK-013 | 通过 [MemoryRetrievalService.retrieve](../backend/app/services/memory_retrieval_service.py) 处理显式回忆和按需召回，注入前重新复核。仅真实用户输入可按开关进入[候选提取](../backend/app/services/memory_candidate_runtime.py)。调度器生成的消息、导入历史、工具结果和子任务输出均须带来源，排除自动提取。保留本人拒存、审核、纠错和遗忘。 | [✅](../backend/tests/test_memory_retrieval.py) | 2026-12-24 |
| TASK-014 | 在 [AgentArtifactStore.create / get](../backend/app/services/agent_artifact_store.py) 和 [观察结果投影](../backend/app/services/tools/observation_projection.py) 沿用既有大小限制保存大结果。模型只接收来源、摘要、覆盖范围、引用和回读方法。复用已有产物列表与读取工具，按范围分页，失效后拒绝回读。新路径不再重写整份 run.calls。 | [✅](../backend/tests/test_chat_tool_recovery.py) | 2026-12-24 |
| TASK-015 | 在 [交付服务](../backend/app/services/workspace_artifact_delivery.py) 区分临时分析、可下载附件和正式写回。接入项目修订、版本冲突和下载校验。对话与任务详情显示同一交付状态及证据缺口。依赖 TASK-014。 | [✅](../backend/tests/test_chat_tool_recovery.py) | 2026-12-24 |

**回退**　停用新投影或候选入口，保留旧存储和已审核数据。读回失败时展示缺口，禁止将摘要替换成原件。

### Implementation Phase 5

- **GOAL-005**: 通用 Agent Loop 支持按需发现工具和技能，研究任务可以根据结果变更步骤。以 TEST-012 至 014 验收。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-016 | 以 [ToolCatalog](../backend/app/services/tools/catalog.py) 和 [ToolCandidateSelector.select_async](../backend/app/services/tools/selector.py) 统一内置、已审核 MCP、沙箱脚本的可见范围。候选先返回标识与摘要，选中后提供完整 Schema。由 [ToolExecutor.execute](../backend/app/services/tools/executor.py) 按当前权限再检查。动态发现不得生成绕过执行器的通用代理。 | [✅](../backend/tests/test_tool_planner_progress.py) | 2026-12-24 |
| TASK-017 | 在 [PluginMarket](../backend/app/services/plugin_market.py) 和 [SkillCatalog.resolve_for_execution](../backend/app/services/skill_catalog.py) 统一安装、版本、撤回和资源加载。优先用户显式选择，其次匹配已安装技能。原批准说明作为本人在原有范围内可撤回的说明型 Skill 迁移，保留来源，不带执行权限。 | [✅](../backend/tests/test_plugin_market.py) | 2026-12-24 |
| TASK-018 | 在 [ToolActionGuard](../backend/app/services/tools/action_guard.py) 和现有授权服务统一判定允许、请求审批或拒绝。显式禁止、敏感外发、跨项目、工作区只读和撤权优先。每次执行、恢复、复用旧结果均复核。预授权绑定资源、动作、工具或脚本版本、次数、有效期及接收人。依赖 TASK-016。 | [✅](../backend/tests/test_schedule_research.py) | 2026-12-24 |
| TASK-019 | 在 [run_agent_graph](../backend/app/services/agent_graph/agent_graph.py) 与 [apply_plan / observe_round](../backend/app/services/agent_graph/tool_rounds.py) 分批去除按业务关键词强制工具顺序的分支。报告格式和研究方法迁到 Skill。保留预算、无进展停止、依赖、显式限制及真实交付校验。模型可直接答、调用、澄清、改计划或结束。依赖 TASK-016 至 018。 | [✅](../backend/app/services/tools/agent_planning.py) | 2026-12-24 |
| TASK-020 | 用同一研究目标分别测试完整来源、缺失来源、用户只允许本地资料和期间撤权。对照 [完成验证](../backend/app/services/tools/completion_verifier.py) 及实际文件，移除已被通用路径覆盖的旧分支和不可达配置。依赖 TASK-019。 | [✅](../backend/tests/test_schedule_research.py) | 2026-12-24 |

**回退**　恢复上一个工具选择与规划版本。已有运行固定其运行时版本，恢复不兼容时转人工核对。安全限制不随选择策略回退。

### Implementation Phase 6

- **GOAL-006**: 完成存量兼容与切换演练，统一入口在没有 OpenClaw 的环境中独立运行。以 TEST-015、016 验收。切换前需要单独授权。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-021 | 在 `backend/scripts/` 增加迁移盘点与可重复执行的转换命令，默认只读预览。按账号核对线程、活动计划、待审批、授权余量、未确认外发和成果引用。输出脱敏差异及不支持项。保留旧主键关联和原始记录。 | [✅](../backend/tests/test_workspace_handoff.py) | 2026-12-24 |
| TASK-022 | 在隔离副本按第 7 节切换单个本人账号，完成周报全链路、模拟重复执行和一次回退演练。验证停用旧服务后的启动、健康检查、浏览器深链和附件回读。依赖 TASK-021。 | [✅](../backend/tests/test_legacy_execution.py) | 2026-12-24 |
| TASK-023 | 获准发布后先完成停写备份与切换，再核对至少一个完整计划周期和所有旧运行。无活动旧任务、未决回执或不兼容能力后，清理 [Supervisor](../deploy/supervisord.conf)、[启动脚本](../deploy/run_services.sh)、旧网关、个人 Worker、自启入口及旧界面依赖。保留历史读取和备份恢复说明。依赖 TASK-022。 | [✅](../backend/tests/test_personal_tasks.py) | 2026-12-24 |

**回退**　按第 7 节执行，旧处理器停止与删除分两次交付。退役完成前不删除任何旧数据表。

### Implementation Phase 7

- **GOAL-007**: 在单 Agent 路径稳定后验证按需委派价值。TEST-017 通过后单独决定是否默认启用。

| Task | Description | Completed | Date |
| --- | --- | --- | --- |
| TASK-024 | 在 [AgentWorker](../backend/app/services/agent_worker.py) 和聊天图复用现有运行与事件，增加父运行引用，先限一层、最多三个子任务。按可用槽位并行，父等待时释放槽位。权限只缩小，共享请求、时间和工具预算。默认只读，独立沙箱限已授权发行脚本。 | [✅](../backend/tests/test_branch_service.py) | 2026-12-24 |
| TASK-025 | 在任务详情按父子关系展示状态、公开结论、依据和产物。取消父任务后撤销子租约并核对已提交作业。只有父任务能申请正式修改或外发。对相同题目比较单 Agent 和委派的交付质量、耗时及费用。依赖 TASK-024。 | [✅](../backend/tests/test_branch_analysis.py) | 2026-12-24 |

**回退**　关闭新委派，保留已生成证据和审计，主任务可继续使用单 Agent 路径。

## 3. Alternatives

- **ALT-001**: 长期并行维护两套助手会让同一工作区继续出现两种工具范围和恢复语义。只在迁移窗口保留两套入口。
- **ALT-002**: 直接把 DSH 桌面或 SDK 引入服务器会额外引入会话归属、宿主工具隔离、模型适配和检查点迁移。当前选择参考上游边界，复用现有工作台代码。
- **ALT-003**: 一次性把所有记录改成 AgentRun 会改变 ChatRun 的消息外键、AgentRun 的审批关联和旧计划恢复含义。采用统一读模型、单一新写路径与历史兼容读取。
- **ALT-004**: 通过提示词决定权限、文件写入和完成状态无法处理撤权及断线。保留服务端的确定性检查，逐类移走只影响业务步骤的规则。

## 4. Dependencies

- **DEP-001**: 现有 PostgreSQL、Redis、pgvector、私有上传目录、索引和 Supervisor。按[部署手册](../deploy/README.md)核对实际角色与数据库连接预算。新模式先在隔离环境运行。
- **DEP-002**: 模型通过现有适配层调用，保留 OpenAI 兼容、vLLM、Ollama 和 Anthropic 配置。按实际能力选择原生函数调用或已有结构化规划路径，缺失能力明确展示。检索模型和云端调用费用单独记录。
- **DEP-003**: 需要代码执行时依赖已就绪的 [OpenSandbox](../deploy/SANDBOX.md)。不可用时禁用对应工具并展示原因。外部 MCP 与网页工具沿用原凭据和联网策略，均可在离线测试中替换。
- **DEP-004**: 阶段 1 至 6 顺序执行。阶段 3 可先让合成任务跑通调度，切换真实计划必须完成阶段 4、5 的授权和交付等价验证。阶段 7 不阻塞产品合并。

## 5. Files

以下为改动归属，具体入口见各阶段任务。新增文件均在实施对应阶段时创建。

- **FILE-001**: `frontend/src/app/{page.tsx,chat/page.tsx,tasks/page.tsx}` 和 `frontend/src/components/{chat-app.tsx,task-dashboard.tsx,assistant/}` 承接入口、历史、审批和成果。
- **FILE-002**: `backend/app/api/routes/{chat_runs,personal,agent_runtime,workspace_runs}.py` 负责新旧读取适配和鉴权，`workspace_runs.py` 为合并查询入口。
- **FILE-003**: `backend/app/models/{chat_run,agent_runtime,personal}.py`、`backend/migrations/versions/` 与 `backend/scripts/` 负责触发关联、归属、续聊映射、审计和迁移。
- **FILE-004**: `backend/app/services/` 下的 agent_worker、chat_run_service、agent_graph、tools、personal_* 负责执行合并。上下文、记忆、Skill、沙箱与文件服务继续负责各自业务边界。
- **FILE-005**: `integrations/openclaw/`、`deploy/` 及对应测试在阶段 6 核对引用后退役旧角色。仓库根说明、架构、助手、工具和部署手册随实际切换更新。

## 6. Testing

每阶段均记录代码版本、数据条件、用例、通过与失败数、跳过项、复现入口及回退结果。使用隔离数据库、Redis、上传与索引目录、独立端口和合成账号数据。故障注入与回放不得直接触碰正式资源。

| 验收项 | 操作与通过标准 |
| --- | --- |
| TEST-001 | 构造同项目、跨项目、无项目的两个任务。模型请求暂停另一任务均拒绝。本人直接暂停、恢复正常。 |
| TEST-002 | 网页首段相同、尾部变化，分别返回截断、未知、完整三种元数据。前两种不得判全文一致。完整来源能发现尾部变化，完整未变的文件不产生新修订。 |
| TEST-003 | 审批期间改变输入修订、脚本发行、镜像或资源限制，旧审批不得执行。拒绝、双击、过期、恢复重复回调分别验证，成功路径只创建一次有效执行。 |
| TEST-004 | Playwright 在桌面和移动端验证登录、新对话、切换工作区、历史续聊、任务审批、下载、旧深链及公开分享。无新增页面错误。并发续聊仅一份映射。 |
| TEST-005 | 两个账号及两个项目交叉查消息、任务计数、审批、事件和成果。非所有者不可见，普通账号不能因入口统一获得个人授权。 |
| TEST-006 | 手动、单次、每日、周一至周五任务覆盖停机补跑、双 Worker 争抢、暂停恢复与时区边界。相同计划时刻只触发一次，手动执行不改变下一次时间。 |
| TEST-007 | 后台任务持续运行和等待工具时，独立会话可先完成对话。同会话顺序稳定。中途杀掉隔离 Worker，旧租约无法写入，新租约复核回执后恢复。 |
| TEST-008 | 断开 SSE、乱序及重复送达、裁剪旧事件。快照与后续序号拼接后不重不漏。界面刷新不会重新发起模型、工具或文件操作。 |
| TEST-009 | 用超过 100 轮的合成长对话和受限模型窗口，核对早期明确限制、完整调用对、摘要缺口和最终预算。超大结果可从授权引用中找回指定尾段。 |
| TEST-010 | 同义改写查已审核记忆，分别测试关闭、拒存、纠错、遗忘、跨项目及审批期间撤销。定时提示、工具文本、子 Agent 输出不能被当作用户原话保存。 |
| TEST-011 | 同一任务下载草稿、拒绝写回、批准写回、目标冲突、回读失败。分别检查附件字节、项目版本和来源，缺任何必要回执不得显示完整成功。 |
| TEST-012 | 安装一个已审只读 MCP 和一个 Skill，检查未启用、启用、按需加载、升级、撤权及回滚。会话中途变更定义需重新核验，主图无需为此新增专用分支。 |
| TEST-013 | 同一目标用不同措辞、不同工具可用性执行。允许动态换路，明确禁网、要求只预览、超预算、提示注入和敏感外发均保持限制。 |
| TEST-014 | 走完第 1.1 节周报案例，另测普通问答和只需下载附件的任务。两者无需指定 Markdown 原件。记录工具选择、请求用量、耗时、实际交付及失败原因。 |
| TEST-015 | 同一存量副本重复迁移两次，按账号对账历史、计划、下次触发、授权余量、待审批与产物引用。重复迁移新增业务记录为零，回退后不重复触发。 |
| TEST-016 | 隔离环境关闭旧网关和个人 Worker，验证统一对话、定时运行、审批、授权撤销、下载、各模型适配和服务探针。缺少真实供应商验证时标明模拟范围。 |
| TEST-017 | 子任务超时、重复返回、尝试提权和父任务取消时，仍满足总预算、权限、来源追踪及唯一正式交付。只有可复现地改善目标任务质量或耗时且费用在预算内，才扩大启用范围。 |

**观测方法**　上线前在同一隔离数据集记录交互排队时长、首条可见事件延迟、模型输入量、工具结果入库字节数、单次刷新请求数和审批等待时间。对同一工作负载同时给出样本量、中位数与 P95。连续两次回调、重启和拒绝审批用例中，重复正式写入、错误授权及跨账号可见数均须为零。

**执行依据**　安全用例先扩展 [个人任务测试](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/tests/test_personal_tasks.py) 与 [个人工具测试](https://github.com/GengNSCUTer/ai_web_studio/blob/8cf98652f33187732d0a4067889ec0d5bea343c0/backend/tests/test_personal_tools.py)。运行恢复覆盖 [PostgreSQL 回归](../backend/tests/test_chat_runs_postgres.py)。按[后端开发](../backend/README.md#定向检查)执行相关测试及编译检查，按[前端开发](../frontend/README.md#检查与生产构建)执行 ESLint、构建和浏览器冒烟。

**效果比较**　参照[评测指南](../docs/evaluation.md)保留既有 Agent 200 题原题与评分口径。先离线跑受影响的题型，再在有预算的环境用同一模型、工具与资料做成对比较。按普通问答、单工具、多工具、文档分别报告完整交付率、部分交付率、首响应和总耗时、Token、工具次数与失败原因。安全用例全部通过、无重复副作用、同题可核验交付无未解释退化方可切流。模拟与真实结果分列，未执行的样本不得计作通过。

## 7. Risks & Assumptions

- **RISK-001**: 新旧调度同时领取可能重复写回。按计划唯一归属和触发唯一约束切换，回退也要核对已领取的时刻。
- **RISK-002**: 旧网关会话和图检查点不可相互恢复。旧执行由原运行时完成。长时间等待审批的保留旧处理器，无法继续时由本人决定取消或重新发起，禁止自动重放。
- **RISK-003**: 已有预授权、通知、技能可能依赖旧入口。仅保留能证明范围一致的授权，绝不重置使用次数。无法映射的先暂停并提示重新确认。存在启用中的飞书计划或未确认投递时，保留对应渠道处理，完成迁移或由本人明确停用后才能退役。
- **RISK-004**: 删除或撤权后，摘要、缓存、历史引用、已生成附件可能仍包含旧内容。分别复核可见性，重建受影响的派生上下文，向用户说明原有历史与已下载副本的边界。
- **ASSUMPTION-001**: 以现有 `feature/personal-agent` 为后续工作分支。文档确认产品和技术方向，正式发布、数据迁移与外部计费操作按各阶段实际授权安排。
- **ASSUMPTION-002**: 新计划默认沿用现有日历与时区语义。北京时间的周一至周五按星期计算，不自动处理法定节假日和调休。工作区新增的自主公开检索权限默认关闭，原任务的文件和 URL 限制不得因迁移放宽。
- **ASSUMPTION-003**: 当前版本使用 Web 做操作与审批。Windows 本机助手及未来通过 MCP 接入云端可独立研究，不占用本次实施路径。

### 切换与回退操作顺序

1. **盘点**　记录实际代码版本、迁移头、Worker、队列、在途作业和使用旧渠道的计划。在隔离副本演练迁移、对账、恢复和反向切换，未映射记录逐项留在原路径。
2. **扩展**　按[升级手册](../deploy/README.md#升级)停写并备份数据库、文件、索引及部署配置。先增加可兼容字段与索引，默认沿用旧归属。验证备份可读、记录数和恢复路径后再开放写入。
3. **小范围切换**　本人账号先行。暂停旧路径领取待切计划，核对最后触发、已提交作业、到期时间及剩余授权，再事务切换归属。运行中任务不换执行器。普通账号验证入口兼容后再扩大范围。
4. **观察**　按运行来源查看积压、等待时长、审批重复、丢失回执、租约接管、模型费用和下载校验。出现越权、重复副作用、丢失历史或无法解释的对账差异，立即停止扩大范围并暂停相关写操作。
5. **回退**　停止新领取，保留已提交结果和新增数据。恢复兼容版本及可安全交还的计划归属，逐项核对外部动作。仅在数据损坏且已核定恢复点和新增写入处理方式后按[恢复手册](../deploy/README.md#恢复演练与回退)恢复备份。数据库回退无法撤回已经发生的外部操作。

## 8. Related Specifications / Further Reading

- 项目现状见[文档导航](../docs/README.md)、[系统架构](../docs/architecture.md)、[个人助手](../docs/assistant.md)、[聊天与上下文](../docs/chat.md)、[长期记忆](../docs/memory.md)、[知识库](../docs/knowledge.md)和[工具与交付](../docs/tools.md)。
- 上游对照固定在 [DeepSeek Harness 官方仓库的 dsh-v0.3.0-rc.4 标签][dsh]。重点核查 [Agent Loop][loop]、[Scope][scope]、[Tools][tools]、[Skills][skills]、[Compaction][compact]、[Spill][spill]、[Session Reference][reference]、[Approval][approval]、[Session Projection][projection]、[Schedule][schedule]、[Deliverables][delivery] 和 [Subagent][subagent]。引用标签可复查设计依据，未增加上游依赖。

[dsh]: https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4
[loop]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/packages/core/agent-loop/README.md
[scope]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/scope.md
[tools]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/tools.md
[skills]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/skills.md
[compact]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/compaction.md
[spill]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/spill.md
[reference]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/session-reference.md
[approval]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/approval.md
[projection]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/session-projection.md
[schedule]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/schedule.md
[delivery]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/deliverables.md
[subagent]: https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/docs/subsystems/subagent.md

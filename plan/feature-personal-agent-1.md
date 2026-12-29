---
goal: '在 AI Web Studio 工作区实现能持续跟进个人目标、按证据提醒并吸收反馈的 Personal Agent'
version: '1.0'
date_created: '2026-12-29'
last_updated: '2026-12-30'
owner: 'AI Web Studio 维护者'
status: 'Completed'
tags: [feature, personal-agent, workspace, rag, evaluation]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

**Personal Agent 实施计划 · 从持续跟进一项技术决策开始**

用户只交代一次“为什么当初没选它、什么变化值得再看”。助手按约定检查资料，合并重复信息，必要时给出原文、旧判断和下一步建议。用户改口后，后续运行按新条件办。先把这一件事做好，再把有效方法迁移到论文追踪、求职和项目管理。

**改造难度中等，难点是跨次决策和可靠交付。** 以 `d462061` 为起点，沿用一个工作区、一套 Agent Worker、一个任务中心。保留聊天、现有计划、记忆、审批和报告路径。单人熟悉仓库的估计如下，含开发与定向验证，不含等待用户反馈、外部模型限流及正式上线窗口。

| 可交付结果 | 阶段 | 增量人日 | 到这里能验证什么 |
|---|---|---:|---|
| 可回放的七天委托与复用样例 | 1 | 2–3 | 真正需要模型判断的地方，能否直接使用上游能力 |
| 在网页点“检查一次”，用户能修改条件再跑 | 2–3 | 5–8 | 累计 7–11 人日，先做出一条本地闭环 |
| 自动检查、公开资料、站内提醒、对照实验 | 4–5 | 6–9 | 累计 13–20 人日，达到可试用和面试演示的首版 |
| 从反馈生成可撤销的个人方法 | 6 | 4–6 | 可独立延期。已有跨任务重复纠正后才值得做 |

**贯穿案例（模拟数据）**　用户在“文档解析选型”工作区写下“我们放弃 A 是因为离线环境识别不了中文表格。出现值得复测的证据再提醒我，不改配置”。用户甲只接受离线方案，用户乙允许联网，二人用隔离账号或独立回放数据，绝不共享私人资料。

| 时间 | 当时可见的信息 | 甲应看到的结果 |
|---|---|---|
| D1 | 项目笔记和旧版失败样例 | 确认目标、来源、频率、停止方式，记录旧判断 |
| D2 | 只更新了界面 | 运行可查，无提醒 |
| D3 | 官方新增云端中文表格识别 | 不提醒甲。乙若满足其他条件，应收到一次建议 |
| D4 | 三篇文章转载 D3 的同一发布 | 不重复提醒，不把转载当成多份独立验证 |
| D5 | 测试版支持离线识别 | 首次提醒，指出尚未在本地验证。甲反馈“以后只看稳定版” |
| D6 | 测试版更新，指定来源暂时打不开 | 显示检查不完整，保留重试机会。恢复后仍不推测试版 |
| D7 | 稳定版保留离线能力 | 展示原文、先前阻碍、变化及复测清单。用户确认已处理并停止后，迟到结果不能产生新提醒 |

## 1. Requirements & Constraints

### 已有基础与实际缺口

| 已核实的入口 | 能直接沿用 | 必须补齐 |
|---|---|---|
| [计划路由](../backend/app/api/routes/workspace_schedules.py)、[调度](../backend/app/services/schedule_service.py) 的 `draft/control/manual/schedule_due` | 绑定账号、专属会话、日历、请求去重、禁止重叠 | 新增可选交付方式“持续跟进”。专属会话保持只读，反馈走任务中心 |
| [执行分流](../backend/app/services/chat_execution_service.py) 第 94–102 行、[研究准备](../backend/app/services/schedule_research.py) 第 46–103 行 | 公开检索范围、本轮工具证据、上下文预算 | `history_rows=[]`，上次核验回执只给运行和修订 ID。另存用户确认的条件、已处理事件和待查问题 |
| [运行结算](../backend/app/services/chat_run_service.py) 第 497–566 行、[交付核验](../backend/app/services/schedule_delivery.py) | 租约、取消、用量、来源和版本检查 | 现在传入 `schedule_evidence` 会走报告逻辑。跟进结果要单独结算，不能触发生成附件、消耗预授权或写回 |
| [技能加载](../backend/app/services/skill_bundle.py)、[技能目录](../backend/app/services/skill_catalog.py)、[记忆](../docs/memory.md) | 已有说明型技能和用户发言的记忆提取规则 | 计划输出不进入普通记忆提取。显式反馈先只影响当前委托 |
| [计划对话框](../frontend/src/components/workspace/schedule-dialog.tsx)、[计划详情](../frontend/src/components/workspace/schedule-panel.tsx) | 现有入口、资料选择、试跑、暂停、停止 | 补跟进条件、待看建议、处理结果和证据回查。避免继续扩大 `chat-thread.tsx` |

### 产品边界

- **REQ-001**: 只有已绑定本人且选择工作区的用户可显式创建 `delivery=followup`。旧计划默认行为不变。每个计划跟进一个目标，输入为用户目标、选定资料、上次判断和提醒条件。通过现有草稿与确认两步启用。
- **REQ-002**: 每次检查输出“无需提醒”“已备好草稿”“建议查看”之一。系统另记“检查不完整”和“已失效”。静默指不产生待看卡片、弹窗或外发。专属会话和运行历史仍有最短状态记录，能查明原因。
- **REQ-003**: 用户可标记已处理、暂缓至指定时刻、修改条件、暂停、恢复、取消。条件修改只对该计划生效。暂缓到期后下一次检查重新核对证据，禁止直接重发旧建议。取消为终止，暂停可恢复。
- **REQ-004**: 建议必须能回答“为什么现在、依据是什么、跟上次相比变了什么、我该做什么”。相同事实的转载只算一次。未复测的功能不声称已验证。新版本或影响结论的新事实可以再次提醒。
- **SEC-001**: 复用 `Owner`、`get`、`check_scope` 和 [ResearchScope](../backend/app/services/research_scope.py)。本地只读所选文件。联网必须显式开启并单独填写公开主题，私有条件、反馈、历史摘要均不得拼入外部搜索词。新增禁网要求立即阻断已有联网跟进。资料与技能不能授权工具。
- **SEC-002**: 首版只读、只交付给本人。禁用并行委派、主动外发、自动写回、桌面感知和自动安装技能。计划内不默认带入聊天历史、全库资料或全局记忆。需要更换资料或公开主题时，新建计划并重新确认。
- **SEC-003**: 新建跟进、反馈和查看结果均复核本人及工作区。模型调用前和结算时复核状态、来源与版本。已撤销来源不再进入后续请求或当前卡片。已提交的历史按原会话权限保留，提示用户停止跟进与删除历史是两个操作。
- **CON-001**: 不新增进程、调度器、向量库或消息网关。不修改原有计划的暂停语义。沿用 PostgreSQL 事务、版本号、主键和已有运行锁。新增数据只服务于记录跨轮判断、处理反馈和防止迟到结果。
- **GUD-001**: 决策先按权限和完整性过滤，再由模型判断相关性，最后由服务端决定能否展示。能用文件修订、用户明确条件或已处理记录判断的情况先用程序处理。新项目需求先查现有模块和上游，验证复用成本再增加依赖。
- **PAT-001**: 计划保存用户意图，`ChatRun` 保存执行事实，跟进记录保存判断和反馈。任何旧结论都只能用作比较，不得充当本轮新证据。

### 复用清单

| 来源 | 具体拿什么 | 集成边界 |
|---|---|---|
| [Hermes 监测技能 0.1.0](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/skills/research/competitor-news-monitor/SKILL.md#L56-L83) 与 [引用技能 1.3.0](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/skills/research/grounded-citations/SKILL.md#L221-L248) | 优先按 MIT 改编增量检查、事件合并、重要性判断和来源限制说明，组成一个有版本的中文说明型 Skill | 原始 `metadata.hermes` 是嵌套对象，本地 `_metadata` 只接受字符串映射。转换元数据，移除宿主目录、上游命令、私有调度和发送动作。只使用本地允许的证据标签 |
| [Nod 评测汇总](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/evals/src/proactivity.ts) 与 [场景库](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/evals/src/world/proactivity-stress.ts) | 优先原样复用 `summarizePopulation`，用一个离线适配器传入本项目结果。选取改目标、重复来源、已处理竞态、暂缓与来源中断等情形改编 | 汇总模块只导入类型，独立放在评测目录。场景库依赖 Nod 自身测试框架，仅移植可独立的合成材料和判定条件。Python 服务无 Node 运行时依赖 |
| [Pipali 历史视图](https://github.com/khoj-ai/pipali/blob/1d53a238e7cab463713e69754539160095a86df0/src/server/automation/history.ts) 与 [Nod 主动工作](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/src/server/proactivity.ts) | 借鉴按轮裁剪、检查变化、准备草稿、决定是否提醒的顺序 | 两者耦合自己的会话结构、数据库和执行框架。由现有 SQLAlchemy、ChatRun 和工具证据链承载，避免重复维护工作区、登录和执行状态 |
| 本项目自行设计 | 哪些信息属于个人委托、如何比较前后结论、反馈何时作废、哪些结果值得提醒、怎样验证效果 | 这些接口必须服从用户的工作区范围、当前授权和消息生命周期 |

## 2. Implementation Steps

按阶段顺序执行。表内“前置”指同阶段的直接依赖，未指定的任务可并行。完成时在原行填写 ✅ 和日期。下文新增路径与接口均为拟开发项。后端服务路径相对于 `backend/app/services/`，其余按仓库根目录或第 5 节给出的目录定位。

### Implementation Phase 1

- **GOAL-001**: 先验证复用和评测路径。完成 TEST-001、TEST-002，交付不联网、不写业务库的七天回放。模拟评测只证明流程正确。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-001 | 在 `backend/evals/personal_followup_v1.json` 编写 4 组各 7 个时点的合成轨迹。开发组为离线甲、联网乙，留出组为论文勘误、依赖升级。每一步分开保存可见事件、当时已给出的反馈、预期动作、必要引用和禁做动作。另设来源未变的重复检查，仅作单测，不混入 28 个时点。 | ✅ | 2026-12-29 |
| TASK-002 | 按 DEP-002 复核两个 Hermes 文件，改编为 `backend/app/skill_manifests/followup/SKILL.md`。用 `skill_bundle.load_skill_bundle` 解析，新增 `SkillCatalog.followup_method()`，仅按固定路径读取审核过的方法，工具列表为空。原始技能仅作兼容性样本，不自动导入账户。 | ✅ | 2026-12-29 |
| TASK-003 | 按 DEP-003 处理 Nod 汇总文件，在 `scripts/summarize_followup.mjs` 加离线转换。用 4 组合成记录验证成功、重复、漏报、零分母和费用未知。运行时只读取指定的本地结果文件。 | ✅ | 2026-12-29 |
| TASK-004 | 前置 TASK-001、TASK-003。新增 `scripts/evaluate_followup.py` 的 `replay()` 和 `score()`，按模拟时钟逐步开放资料。先实现明确规则组与预录决策回放，输出逐例证据和原始计数。任何策略不得读取未来信息或评分字段。 | ✅ | 2026-12-29 |

### Implementation Phase 2

- **GOAL-002**: 沿用计划创建、试跑和 Worker，跑通一次只读本地判断。完成 TEST-003、TEST-004。首批仅开放手动运行，旧计划稳态通过。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-005 | 在 `backend/app/models/personal.py`、`backend/app/models/__init__.py` 和 `backend/migrations/versions/20261229_01_持续跟进.py` 实现下表持久化。当前父修订 `20261224_06`，实施前核对实际唯一 head。旧数据保持空值。在 `backend/app/core/config.py` 增加默认关闭的 `AIWS_PERSONAL_FOLLOWUP`。 | ✅ | 2026-12-29 |
| TASK-006 | 前置 TASK-005。在 `backend/app/schemas/schedule.py` 的 `Draft`、`schedule_service.py` 的 `draft/check_scope/describe/detail/_enqueue` 接入 `delivery=followup`。初始要求工作区、手动、至少一份本地资料，禁用报告目标和并行试跑。复用现有幂等键，重试按创建参数比较。入队时同事务保存当前规则版本。确认起即支持暂停、取消和恢复时更新版本。 | ✅ | 2026-12-29 |
| TASK-007 | 在新文件 `followup_decision.py` 实现 `FollowupDecision`、`decide()`。模型仅可提议 `quiet/prepare/notify`，逐项给出事件、变化、影响、下一步、证据标签和短引文。Pydantic 拒绝额外字段，标签必须指向本轮可见正文，短引文须与原文一致。缺证、格式错误或截断不得计为成功沉默。 | ✅ | 2026-12-29 |
| TASK-008 | 前置 TASK-006、TASK-007。由 `chat_execution_service.py::prepare_existing_turn_execution` 优先分流，新增 `followup_context.py::prepare_followup()`。从 `schedule_context.py::_evidence` 提取共用的受限文件读取，附文件 ID、当前修订和正文标签，保留原路径输出。核对版本和正文，按下表组装上下文，调用 `require_fit`。 | ✅ | 2026-12-29 |
| TASK-009 | 前置 TASK-008。给 `chat_execution_models.py::ChatExecutionContext` 增加可空跟进上下文。在 `chat_run_worker.py::_execute` 复用租约、取消、`start_generation` 和原 Provider。由 `chat_stream_service.py` 共享受超时约束的事件读取，私下收齐结构化候选并统计用量。原始 JSON、推理片段不经 `append` 和 SSE 发布。 | ✅ | 2026-12-29 |
| TASK-010 | 前置 TASK-009。新增 `followup_service.py::settle()`，在 `chat_run_service.py::finish` 已处理租约、取消、时限、长度限制后、正式写消息和发事件前，同事务提交判断及用户可见摘要。跟进上下文与 `schedule_evidence` 互斥。验证停用、版本冲突、重复结算时没有新提醒、附件、审批或文件修订。 | ✅ | 2026-12-29 |

**持久化与结算约定**

| 位置 | 保存内容及用途 |
|---|---|
| `personal_tasks` | 沿用 `goal` 表达原始委托，`delivery` 取新增值 `followup`。新增可空 JSON `followup_spec` 仅保存初始条件。用现有 `draft` 的参数比对处理同键重试。勿把反馈写回原请求字段 |
| `followup_states` | `task_id` 为计划外键兼主键。保存 `version`、当前条件、用户确认的上次判断、待查问题、暂缓到期时间、最近完整检查的运行 ID。版本从 1 开始，条件、反馈、暂停、恢复、取消或方法切换均递增。停用再恢复不能让旧运行重新生效 |
| `followup_checks` | `run_id` 为 ChatRun 外键兼主键。记录计划 ID、入队时版本、结果、资料修订引用、简短理由、建议和处理状态。反馈按版本追加到该轮的 JSON 数组，保留操作者、动作、修改内容和时间，便于后续回放。按计划和创建时间索引。运行是否成功仍以 ChatRun 为准，失败时不能留下待看项。清理从属记录时先核对两个父对象的删除路径 |
| 事件判重 | 首版每项跟进每轮至多展示一张合并卡，内含多条变化。逐条按计划、规范化对象、版本或事实、适用条件同已通知及已处理记录比对。URL 仅作来源。不同证据只改变出处时合并，范围或结论实质变化时可再提示。无法确定是否相同时先备稿。计划行锁下复查，禁止仅用模型生成的事件名判重 |
| 上下文 | 始终包含目标、有效条件、上次判断、最近待查问题、本轮获准正文。只取同计划最近 3 次有效结论，每次最多 400 字，按完整轮裁剪。更早处理记录由程序查重。无完整证据或预算装不下必要输入时标为检查不完整。敏感资料、已撤销证据及其派生摘要不再注入 |
| 结算 | `quiet` 只记状态，`prepare` 保存私有草稿，`notify` 才产生待看项。系统保留 `incomplete` 与 `superseded`，两者不推进最近完整检查。Worker 失败、取消、超时仍走原终态。提交前重新读取计划和权限，统一锁顺序，反馈事务只锁计划与跟进状态，不等待运行锁。模型和网络调用在锁外 |

### Implementation Phase 3

- **GOAL-003**: 用户可在现有网页完成首次手动体验，反馈影响下次检查。完成 TEST-005、TEST-006，不要求外部服务账号。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-011 | 在 `backend/app/api/routes/workspace_schedules.py` 增加 `GET /workspace/schedules/{key}/followup` 和 `POST /workspace/schedules/{key}/followup/feedback`，沿用 `Owner`。由 `followup_service.py::feedback()` 校验计划、关联运行和期望版本，锁内更新。版本过旧返回 409 并要求刷新。在已有计划列表响应中返回 `followup_enabled`。 | ✅ | 2026-12-30 |
| TASK-012 | 在 `frontend/src/lib/schedules.ts` 扩展 `Plan`、`deliveries` 和 `researchInput`。在 `workspace/schedule-dialog.tsx` 增加“持续跟进”，收集旧判断、变化条件、可读资料。未启用、计划接口返回 404 或无工作区时隐藏新建入口。确认页明确“仅本人查看、不会替你执行”。 | ✅ | 2026-12-30 |
| TASK-013 | 前置 TASK-011、TASK-012。在 `workspace/schedule-panel.tsx` 接入新组件 `workspace/followup-panel.tsx`，展示本次变化、为何相关、原文、待查问题和操作。沿用 `request`、`taskLink`、试跑与暂停入口。状态冲突重新加载。更新取消提示，区分现有计划与跟进卡片的行为。 | ✅ | 2026-12-30 |
| TASK-014 | 前置 TASK-013。新增 `scripts/followup_browser_e2e.py`，把 D1–D7 的模拟发布记录作为本地文件修订逐次手动检查，D6 用暂不可读的资料模拟。重载页面复查条件、卡片和引用。在普通账号、错误工作区和旧计划页面检查不可见性与原有交互。 | ✅ | 2026-12-30 |

创建时 `followup_spec` 含 `criteria`（必填，1–1000 字）和 `prior_decision`（可选，最多 1000 字）。普通交付不得携带此对象。反馈提交 `run_id`、`expected_version` 和 `action`。动作限定 `useful`、`handled`、`snooze`、`revise`，后两项分别附带有时区的未来时间 `until`、完整新条件 `criteria`。有用仅记评价，已处理才关闭该项。修改条件使旧建议退出待看区，保留历史。响应返回当前版本和刷新后的状态。

### Implementation Phase 4

- **GOAL-004**: 接通自动检查、公开资料和站内待看列表。完成 TEST-007、TEST-008。至此可用真实个人委托试跑。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-015 | 在 `schedule_service.py::schedule_due/control` 放开每天、工作日、每周。按现有日历去重、合并错过的触发。开关关闭时暂停新跟进并拒绝创建与执行，保留查看和取消。暂停、取消、撤权或反馈更新后，旧运行即使完成也不发布卡片。恢复需主动操作。 | ✅ | 2026-12-30 |
| TASK-016 | 在 `schedule_research.py::prepare_research` 提取共用证据获取，供 `prepare_followup` 使用。联网跟进允许仅公开来源或混合所选文件，必须有公开主题。调整 `research_scope.py::planner_hint` 避免误承诺报告。拆用 `schedule_delivery.py::collect_evidence` 和只读复查，禁止调用 `finish_report`。公开链接须经完整读取，指定来源缺失时标记缺口。 | ✅ | 2026-12-30 |
| TASK-017 | 前置 TASK-015、TASK-016。新增 `followup_service.py::needs_check()`。仅在本地全部有可核验修订、资料未变、规则未变、上次完整、没有到期事项时跳过模型。跳过仍记录检查和原因，`start_generation(uses_model=False)`。联网来源没有可靠变化信号时继续检查。上次漏读、暂缓到期、资料恢复均要重查。 | ✅ | 2026-12-30 |
| TASK-018 | 前置 TASK-015。通过 `GET /workspace/followups` 返回本人当前工作区的待看卡片，沿用计划游标和所有权过滤。在 `workspace/schedule-panel.tsx` 列表顶部集中展示，刷新和页面重新聚焦时更新。暂缓和已处理卡片退出待看区，原记录从计划详情回查。无需新消息渠道。 | ✅ | 2026-12-30 |

### Implementation Phase 5

- **GOAL-005**: 用同一批事件比较规则、现有计划和持续跟进。完成 TEST-009、TEST-010，形成复现材料和三分钟演示，决定哪些能力保留。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-019 | 在 `scripts/evaluate_followup.py` 加入三组执行。A 为关键词、版本与用户明示规则，B 为现有每次独立执行的计划，C 为带上次判断和反馈的跟进。向各组按时间提供相同的当前要求和获准来源，禁止给 C 额外答案。分开记录模型给出的建议和最终呈现，不能把 B 的每次计划输出都算误报。 | ✅ | 2026-12-30 |
| TASK-020 | 前置 TASK-019。在 `backend/evals/personal_followup_v1.json` 上先用模拟服务检查分母，再在已获授权的隔离环境以相同模型、预算和资料快照独立跑 3 轮。用 `scripts/summarize_followup.mjs` 分别对比 A/C 与 B/C，记录每组样本数、缺测数、费用来源、延迟、逐题翻转。未执行的模型实验明确标为未验证。 | ✅ | 2026-12-30 |
| TASK-021 | 前置 TASK-020。在 `docs/evaluation.md` 记录完整口径和反例，在 `docs/assistant.md` 记录创建、停止和失败处理，在 `docs/architecture.md` 记录结算边界。邀请试用须另获许可。试用者自选目标并标注漏报、打扰和是否采纳，不把维护者体验外推为用户成功率。 | ✅ | 2026-12-30 |
| TASK-022 | 前置 TASK-021。按 `deploy/README.md` 在隔离环境演练启停和回退。录制或现场回放 D3 双人差异、D5 用户改口、D6 故障、D7 建议与停止。展示一次误判和一次无需调用模型的检查。未授权时不执行生产迁移或外部发布。 | ✅ | 2026-12-30 |

**比较与去留。** 首版建议目标是相对 B 减少无用提醒，必要事件召回不低于 B，且至少在一项规则难处理的留出任务上比 A 少一次误报或漏报。分别列出次数和分母，不根据几道题宣称普遍提升。若 A 已足够，简单场景沿用规则。若 C 主要损失来自来源获取，先修读取路径。若条件变化仍反复误报，先解决反馈生效再开启技能学习。

### Implementation Phase 6

- **GOAL-006**: 让用户选择是否把多次纠正变成可复用的方法。完成 TEST-011。缺少重复反馈样本时保留阶段 5 的试用版本，不根据模拟成功自动启用学习。

| Task | Description | Completed | Date |
|---|---|---|---|
| TASK-023 | 新增 `followup_learning.py::propose_method()`。用户在同一工作区选中至少两次本人纠正并主动发起提炼，生成适用范围、操作步骤、例外和依据。去除私有正文、标识和工具授权。候选仅预览，用户可编辑、拒绝或删除。 | ✅ | 2026-12-30 |
| TASK-024 | 前置 TASK-023。复用 `PluginMarket.submit` 私有说明、[PluginService](../backend/app/services/plugin_service.py) 的 `install/enable/rollback` 和 `SkillCatalog.resolve_for_execution`。确认保存和选择在某计划使用分别操作，按工作区和具体发行版本复核。工具列表为空。撤回或版本变化后旧运行不得沿用。 | ✅ | 2026-12-30 |
| TASK-025 | 前置 TASK-024。在 `workspace/followup-panel.tsx` 展示启用位置、来源、停用和回退。用未参与提炼的同类任务比较启用前后重复纠正数、漏报和费用。无收益则默认停用。完成后把有效设计并回长期文档，从导航移除本计划并保留 Git 历史。 | ✅ | 2026-12-30 |

## 3. Alternatives

- **ALT-001**: 整体接入 OpenClaw 或 Hermes。已有网关退出记录，重新接入会同时维护两个调度器、凭据范围和会话身份。需要独立设备控制或即时通信渠道时再评估独立适配器。
- **ALT-002**: 每次读取所有历史。对短任务可作为离线对照，长期易带入过期判断和已撤回资料。保留原记录，给模型按权限提供有限视图。
- **ALT-003**: 只做发布订阅。版本号或固定字段足以决定的场景优先使用它。面对同一版本不同适用环境、跨来源限定条件与临时变更，再比较模型的实际增益。
- **ALT-004**: 先搭建全局记忆系统或多 Agent 团队。首版已能通过现有计划验证单个委托。等失败样本显示确需跨任务检索或并行研究，再沿用现有记忆和分支分析能力。

## 4. Dependencies

- **DEP-001**: 沿用 [后端依赖](../backend/requirements.txt)、[前端依赖](../frontend/package.json)、已有 PostgreSQL、Agent Worker 与模型 Provider。隔离 PostgreSQL 测试需可创建临时库的 `TEST_POSTGRES_URL`。联网和真实模型分别按现有权限及费用授权执行。
- **DEP-002**: Hermes 固定 `1b8559415cba86e7af63a2428cb7c6728dc85760`。两个 Skill 的文件头均声明 MIT。实际移植时在 `third_party/hermes-agent/` 保留[许可原文](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/LICENSE)、作者、原路径、版本及本地改动，随分发物保留。禁止复用第三方凭据。
- **DEP-003**: Nod 固定 `bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5`。评测用 `third_party/nod/evals/src/proactivity.ts`，保留 [Apache-2.0](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/LICENSE) 及 [NOTICE](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/NOTICE)。本机 Node 24 可用于离线适配验证。原文件仅有类型导入，先验证能否在独立目录直接加载。需要改动时标明修改，保留原声明。禁止引入整套桌面、语音或服务端依赖。
- **DEP-004**: 基准提交根目录未见项目 LICENSE。以上为候选来源，实施时逐文件核对上游提交、作者、附带许可、项目实际用途与分发要求，在 `third_party/README.md` 记录。来源或兼容性不能确认时不复制该部分，改用本项目题本和既有评测能力。升级只重跑受影响样例，不自动拉取最新分支。

## 5. Files

- **FILE-001**: [计划模型](../backend/app/models/personal.py)、[模型注册](../backend/app/models/__init__.py)、[迁移目录](../backend/migrations/versions/)、[配置](../backend/app/core/config.py) 负责增量数据和开关。
- **FILE-002**: [请求结构](../backend/app/schemas/schedule.py)、[计划 API](../backend/app/api/routes/workspace_schedules.py)、[计划服务](../backend/app/services/schedule_service.py) 负责创建、调度、反馈和查询。新增接口路径均相对于 `/api`。
- **FILE-003**: [执行准备](../backend/app/services/chat_execution_service.py)、[上下文](../backend/app/services/chat_execution_models.py)、[Worker](../backend/app/services/chat_run_worker.py)、[流式服务](../backend/app/services/chat_stream_service.py)、[运行结算](../backend/app/services/chat_run_service.py) 只增分流和传值。新业务逻辑放在同目录 `followup_context.py`、`followup_decision.py`、`followup_service.py`、`followup_learning.py`。
- **FILE-004**: [本地计划](../backend/app/services/schedule_context.py)、[研究计划](../backend/app/services/schedule_research.py)、[证据收集](../backend/app/services/schedule_delivery.py)、[技能目录](../backend/app/services/skill_catalog.py)、[插件市场](../backend/app/services/plugin_market.py) 提供复用入口。
- **FILE-005**: [前端计划类型](../frontend/src/lib/schedules.ts) 与 [工作区组件](../frontend/src/components/workspace/) 承载入口和卡片。表中 `workspace/` 指 `frontend/src/components/workspace/`。
- **FILE-006**: [现有计划测试](../backend/tests/test_workspace_schedules.py)、[研究测试](../backend/tests/test_schedule_research.py)、[迁移测试](../backend/tests/test_migrations_postgres.py)、[评测目录](../backend/evals/) 和 [脚本目录](../scripts/) 承载新增测试与回放。脱敏前的原始运行只留在本地，不提交个人资料。

## 6. Testing

- **TEST-001**: 在 `backend/tests/test_skill_catalog.py` 验证适配后 Skill 可解析、权限为空、缺失文件不影响普通计划。确认不能触发额外调用、用户目录访问或二次调度。
- **TEST-002**: 新增 `backend/tests/test_followup_replay.py`，回放 28 个时点，校验无未来信息、故障不当静默。Nod 的 `precision` 统计准备成果，不能当作提醒准确率。缺测、无费用、零分母分别保留，不能填 0 美化结果。
- **TEST-003**: 新增 `backend/tests/test_followup.py`，检查开关、草稿重放、同键异参、跨用户和跨项目、旧计划与普通聊天不受影响。开关关闭时没有新跟进执行。
- **TEST-004**: 新增 `backend/tests/test_followup_postgres.py`，覆盖重复触发、双 Worker 接管、模型输出中断、取消与完成竞争、修订变更、禁网和引文不匹配。检查实际事件、消息和数据库。每次运行至多一条结算，原始候选不进 SSE，正式文件改动和外发均为 0。
- **TEST-005**: D3 同一消息对甲乙给出不同结果，D4 不重复，D5–D7 修正生效。另测跨来源相同事件、相同 URL 下新事实、已处理、暂缓到期、暂停后恢复、撤权后旧 Worker 返回。
- **TEST-006**: 在 `frontend/` 对改动文件执行 `npx eslint` 和 `npm run build`。用 Playwright 检查创建、试跑、查看原文、修改、暂停、停止、刷新与控制台错误。真实入口无法访问时记录缺口，不用纯组件测试替代。
- **TEST-007**: 用 [WeeklyTests](../backend/tests/test_schedule_research.py) 同类受控来源模拟正文、摘要、超时、撤权、重复转载和资料内指令。指定资料缺失不能产生“没有变化”结论。纯本地无变化且无需复查时，核对规划和生成调用均为 0。
- **TEST-008**: 隔离 PostgreSQL 验证从现有修订升级、旧计划读取、并发反馈和停用回退。同步更新 [部署手册](../deploy/README.md) 的实际迁移头及核验示例。回退演练中无新增跟进、无自动恢复旧提醒，原计划仍能运行。
- **TEST-009**: 报告应提醒事件及时命中数与总数、有效提醒数与总提醒数、误报、重复、漏报、用户纠正后符合条件的比例、完整检查率、每委托每周请求和费用、P50/P95。全部策略都保留失败和输入缺失。费用含筛查和重试，评审费另列。报告逐例原始计数、三轮均值和翻转，不用模拟耗时代表线上表现。
- **TEST-010**: 改动后从仓库根运行下列现有定向检查，再逐个加入已创建的 `backend.tests.test_followup_replay`、`backend.tests.test_followup` 和 `backend.tests.test_followup_postgres`。要求 Python 3.11 和依赖齐全。数据库用例必须指向隔离环境，明确列出跳过项。执行前后检查差异和敏感数据。
- **TEST-011**: 阶段 6 加入 `backend/tests/test_followup_learning.py`。验证显式确认、拒绝、重复提炼、用户与工作区隔离、撤回、版本变化和技能内容不能扩大权限。回归 `backend.tests.test_plugin_market` 与 `backend.tests.test_skill_catalog`。

```bash
PYTHONPATH=backend .runtime/python311-agent/bin/python -m compileall -q backend/app backend/tests
PYTHONPATH=backend .runtime/python311-agent/bin/python -m unittest -v \
  backend.tests.test_workspace_schedules backend.tests.test_schedule_research \
  backend.tests.test_chat_runs backend.tests.test_chat_tool_recovery \
  backend.tests.test_migrations_postgres backend.tests.test_skill_catalog
```

## 7. Risks & Assumptions

- **RISK-001**: 开关和版本不一致时，老 Worker 可能把新交付当成普通研究。按部署手册停写备份，先迁移，再同步更新 API、Agent Worker 和前端。核对版本并通过一次隔离试跑后只对绑定本人开放。禁止混跑新旧 Worker。
- **RISK-002**: 关闭时先停止跟进触发、暂停计划、取消或等待在途运行，确认待看项不再新增，保留历史。优先回到“新代码关闭功能”状态。已有跟进数据时不直接降表，确需退回旧程序须按已验证的备份方案恢复，不能丢弃期间新增正式数据。
- **RISK-003**: 只按 URL 去重会漏掉同页更新，模型判断又可能把转载当新事件。保留来源与决策理由，出错时退到备稿并允许用户纠正。对指令变化和故障恢复使用独立回放。
- **RISK-004**: 模型可能压低提醒量来制造“省钱”假象。成本始终与漏报、检查覆盖率和采纳共同报告。费率或用量缺失标为未知。
- **ASSUMPTION-001**: 首版服务已有授权的单个绑定账号，按项目隔离。默认演示使用虚构材料，D3 双用户效果用隔离回放验证。扩大到多用户前单独设计配额、授权和数据删除行为。
- **ASSUMPTION-002**: 开发估计假设可使用既有测试环境、文件修订和真实模型配置。若公开网页无法取得完整正文，保持“检查不完整”，先用用户选择的本地发布记录完成验证。
- **ASSUMPTION-003**: 三个待验证问题分别为用户能否接受站内待看、有限历史是否胜过每次独立运行、重复反馈是否足以沉淀技能。按阶段 5 的记录决定后续投入。没有数据前不扩大主动触达权限。

## 8. Related Specifications / Further Reading

- [工作区计划与旧助手迁移](../docs/assistant.md) · [系统架构](../docs/architecture.md) · [工具与权限](../docs/tools.md) · [评测与回归](../docs/evaluation.md)
- [Nod 主动工作评测](https://github.com/n8n-io/nod/blob/bfcf8d30b40d4c6bbfe11760980a35ac1abf5ce5/docs/src/content/docs/how-it-works/proactivity-evidence.md) · [Pipali 长任务历史成本问题](https://github.com/khoj-ai/pipali/issues/60) · [Hermes 后台复盘条件](https://github.com/NousResearch/hermes-agent/blob/1b8559415cba86e7af63a2428cb7c6728dc85760/agent/review_signals.py)
- [OpenClaw 周期检查迁移](https://github.com/openclaw/openclaw/blob/5324429b33c315afa994ddc459287ad17071e3ab/docs/gateway/heartbeat.md) · [CowAgent 委派内容被误记为用户发言](https://github.com/zhayujie/CowAgent/issues/4371)

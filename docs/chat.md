# Chat 运行与上下文维护指南

排查一轮回答，先记录会话 ID、Run ID、助手消息 ID 和 `generation_id`。
同一条助手消息可以重新生成。用 Run 定位一次执行，用生成版本判断结果能否写回。
下文接口路径省略后端统一前缀 `/api`。

## 创建与重试

[路由](../backend/app/api/routes/chat_runs.py)接收请求，[Run 服务](../backend/app/services/chat_run_service.py)负责幂等、配额和状态转换。

| 操作 | 请求 | 返回或检查点 |
| --- | --- | --- |
| 发送新问题 | `POST /chat/runs` | 202 和 Run 快照，保存返回的 ID |
| 转后台 | `POST /chat/runs/{run_id}/background` | 返回原运行快照，只改变执行模式 |
| 重新生成 | `POST /chat/runs/regenerate` | 校验当前轮次，重置助手消息并更新生成版本 |
| 编辑末轮问题 | `POST /chat/runs/edit` | 修改末轮用户消息，启动新 Run |
| 刷新或恢复 | `GET /chat/runs/{run_id}` | 读取本人任务状态、正文和 `last_event_id` |

每次用户操作生成一个 `client_request_id`。提交超时后用同一标识、同一载荷重试。
同一用户重复提交会取回原 Run。复用标识但更换操作或载荷会返回 409。
[消息初始化](../backend/app/services/chat_turn_bootstrapper.py)、Run 和初始事件在创建事务内提交。202 只表示已受理。

普通前台问答首次生成最终回答时，若模型正常结束却完全没有返回正文或思考，系统最多自动补试一次，可能额外计费。使用 OpenAI 兼容接口（含 DeepSeek）时，首个事件到达前收到允许重试的 HTTP 429、500、503 也可使用同一次补试额度。

[补试](architecture.md#统一执行的设计取舍)只重发最终模型请求，不重复规划和工具调用。收到空白、部分正文或隐藏思考，遇到拒答、截断、断流或超时，都不会据此补试。后台任务、计划、并行分析、自主协作和故障接管后的运行也不走这条路径。

[生成流程](../backend/app/services/chat_stream_service.py)与故障接管共用两次最终生成额度。Worker 在等待前写入 `provider_retry` 事件并预占额度，重新发送前复查租约、执行模式和资料权限，两次请求共用总超时。`model_attempts` 记录已占用的次数，不能据此推算账单。运行指标的 `provider_usage_by_attempt` 保留各次已知用量，只有每次都报告的字段才计算总量。

模型必须正常结束并返回非空白正文，回答才可进入复核或完成。若仍无有效正文，检查 `provider_empty_response`。服务繁忙和明确拒答分别对应 `provider_busy` 和 `provider_refused`。缺少结束信号时检查 `provider_stream_incomplete`，响应格式异常时检查 `provider_stream_invalid`。已收到的部分正文可能保留，待复核草稿不会作为最终答案发布。

如果出现 `knowledge_scope_changed`，先检查知识库访问权限和引用片段是否仍然有效。出现 `tool_state_unavailable` 表示无法安全恢复工具执行状态。重新发起前先核对已有成果和操作回执，避免重复执行。

## 如何在新会话中继续文件任务

在任务中心打开原运行。出现「在新会话中继续」时，先核对原目标、已读文件和待补读文件。续办只读清单内的工作区文件，明确排除的文件不会读取。新会话先复核已读文件，不继承旧聊天记录和授权。确认后可能产生模型费用。取消预览不会提交新请求，也不会停止已受理的任务。

若确认后没有收到结果，在**同一标签页、同一账号**下重新打开原运行，核对范围后点「重试确认」。即使刷新过页面，重试仍沿用原请求标识，已受理时会返回已有任务。只有明确需要另一份任务时才选「另开一个会话」。关闭标签页或清除浏览器存储后，先到任务中心检查是否已创建。若提示文件版本或权限变化，先回工作区核对。

## 什么时候转后台

需要继续处理其他工作时，在发送前选择后台运行，或对正在进行的回答选择「转后台」并确认。到任务中心查看后续进度。关闭页面不会取消执行。要同时提问，请新开另一个会话。同一会话在排队、运行、等待工具或取消中都不能追加一轮。

直接创建后台目标时传 `execution_mode=background` 和 `background_confirmed=true`。未指定模式的请求沿用 `interactive`。已有运行切换时只需提交 `background_confirmed=true`。切换不延长截止时间、不重置租约，也不会重新执行工具。下一次领取才使用后台槽位。取消中或已结束的运行不能切换，若需继续请发起新的请求。

任务从首次领取时开始计时。等待工具、恢复排队和故障接管都计入同一时限。到期后保留已保存的回答片段，不再发起生成，也不会发布迟到的正文、来源或审核结果。

确认后台执行不赋予文件写入、联网或外发权限。按时间重复执行的目标另存为[计划](assistant.md#从对话创建计划)。

## 自动模式如何核对进度

在普通 Auto 对话或任务中心的运行详情里，点「调整规划重点」可补充原任务内的偏好，下一次规划时读取，权限范围保持不变。点「暂停规划」后，已提交的操作仍会继续。看到「规划已暂停」后可点「恢复规划」。暂停不延长面板显示的总截止时间。若在进入下一次规划前任务已结束，面板会提示补充内容未送达。

到任务中心展开「运行轨迹」里的「目标核验」。有可验证的要求时，系统在决定下一步、核对工具结果和收到审批或沙箱回执后更新清单。列表最多展示前 24 项，计数覆盖全部目标。还有后续记录时，请继续加载，核对最新状态。

「执行阶段」反映当时查到的资料。「最终保留证据」按实际送入回答模型的内容重新核验。例如[读取两份文件](../backend/tests/test_agent_goal_progress.py)时，如果在第一份读取后中断，接管者会复核已有记录，再继续读取第二份。两份都读过，但最终窗口只保留了一份完整正文时，已核验数会从 2/2 降到 1/2。没有最终核验记录时，不能据执行进度断言证据齐全。工具证据齐全也仍需核对回答结论。

即使提问时没有指定文件名，也可以在运行轨迹中区分「找到文件」和「读取正文」。需要正文依据时，自动模式会优先考虑读取已定位的相关文件，再根据已读内容补查关联资料。某种定位方式执行失败时，规划器可以改用另一种获准的方式。只有列表或搜索记录时，请勿据此认定已经核对过正文。

自动模式仅用工作区只读文件回答时，可以指定短答的语言、长度和格式。[生成提示](../backend/app/services/agent_answer_review.py)要求模型核对比较双方，按短答要求只给答案和支撑各关键前提的正文引用，不加解释。列表或搜索结果不能代替正文，依据不足时仍应说明缺口。

同一次运行中，独立读取工作区文件时，省略首页参数与显式填写默认值的效果相同，系统复核权限和文件版本后可以复用读取结果。

工具失败、重复取得相同结果或没有可用证据时，自动模式可以在原有权限与剩余额度内调整查询。若明确要求读取指定文件、首轮已提供读取工具，模型却直接结束，系统最多提醒模型补证一次。由此继续的各轮只可在工作区内查找和读取文件，不能联网、写入或代替用户审批。补证和后续规划都可能增加模型费用。需要澄清、长期没有进展或额度耗尽时，运行会停止继续查询。

## 在工作区使用自主协作

需要分别查找多份文件、核对关联内容时，绑定账号可在[开关启用后](../deploy/README.md#升级)选择工作区和自动模式，勾选「自主协作」后发送。仅本条消息生效，接口传 `team_mode=true`。它与「并行审阅资料」互斥。请先关闭联网，取消附件、Skill 和 MCP 资料选择。成员仅可列出、搜索和读取已授权的工作区文件。主任务还可检索你明确选中的知识库，沿用原有权限与数量限制。协作不会写入、代为审批或对外发送文件。所选模型仍会处理问题和查到的资料。

模型可以独立完成简单问题，也可以把核查分配给不同成员，按依赖安排先后、补充指引或重新分配。成员返回的定位线索须经主任务读取原文并核验，才能作为回答证据。额外模型请求可能增加时间和费用，详见[团队共享额度](tools.md#自主协作的共享额度)。

在对话或任务详情查看「自主协作」下的任务编号、成员、状态、尝试次数、依赖和线索数。任务板只显示编号和进度。要停止单项，请点对应的「取消」并确认。依赖它的任务可能无法继续，已发出的请求仍可能计费。也可暂停主任务的下一次规划、补充重点或停止整次运行。换页或重连后，以最新版本的任务板为准。

选用知识库的协作任务不能跨会话续办。纯文件任务符合[只读续办条件](tools.md#在新会话中继续文件任务)时，可按现有流程确认续办。只带入原任务及主任务已核实的文件版本，新会话重新核权，不继承协作开关、成员指引或任务板。

## 什么时候使用并行分析

需要对比多份工作区资料时，[启用试用开关](../deploy/README.md#升级)后，绑定账号可以在工作区的自动模式下为本次提问勾选「并行审阅资料」。手动试跑的计划需选中至少两份文件，并设置公开检索主题、交付附件或写回报告。请求传 `parallel_analysis=true`。新一轮和定时触发均不会沿用本次选择。

每次最多增加三次模型请求，可能增加费用和耗时。试用时整次运行最多请求模型 12 次、调用工具 12 次，包含规划、纠错、摘录、最终回答和审核。恢复后不重置额度。普通问答建议保持关闭。

系统优先完成主任务，为最终生成和首次审核各留一次请求。规划时会按实际余额限制新调用。剩余额度不足两份摘录时跳过摘录。若资料仍有缺口，只能根据已核实的部分回答。修订稿必须再审，额度不足时不会发布。见[共享预算回归测试](../backend/tests/test_parallel_budget.py)。

系统为交互保留一个专用槽位。其余可用的交互槽位在新提问与并行分析之间轮流优先领取任务。一边没有可执行的任务时，另一边可以直接使用空位。并行分析仍受账号和全局并发上限约束。

每项只读一份本轮已完整引用、能按修订核对的工作区文本，或一次由主任务获准执行的独立沙箱脚本结果。子任务只把问题和这一份依据交给选定的模型，不调用搜索引擎。可用证据不足、预算不足时，主任务可以直接回答。

到任务中心展开本次运行，核对各项状态、摘录、来源与相关产物。分支成功只表示取到了可核对的依据。写回是否生效，请看主任务的审批和[交付回执](tools.md#查看成果和写回原件)。

## SSE、停止与恢复

1. 用 `GET /chat/runs/{run_id}/events?after=N` 订阅，首次从 0 开始，已应用快照则从其尾号开始。
2. 每次只处理当前 Run 的连续序号。忽略重复事件，缺号或断线时从已连续处理的尾号恢复，避免重复发送问题。
3. `Last-Event-ID` 格式为 `run_id:序号`，与 `after` 同传时取较大值。跨 Run 或超过尾号会返回 400。
4. 事件已裁剪时，收到 `run_snapshot` 要用快照替换本地正文，再从其尾号续读。终态尾游标也可能收到快照。
5. 根据快照或终态事件结束等待。连接关闭本身不能证明任务成功或已取消。

`run_mode` 通知模式变更，`run_progress` 用已提交的步骤、等待事项、用量与成果引用更新进度。恢复时以快照里的 `progress` 为准。等待审批时去任务中心核对原始申请，审批通过后还要看实际执行回执。

参考[前端事件处理](../frontend/src/lib/chat-run-events.ts)和[聊天组件](../frontend/src/components/chat-thread.tsx)。
服务端先登记唤醒信号，再分页读已提交事件。积压时立即翻页，空闲时等待通知或轮询。
[PostgreSQL 通知](../backend/app/services/chat_event_listener.py)只负责唤醒，漏通知仍可从数据库回放。

停止按钮调用 `POST /chat/runs/{run_id}/cancel`。关闭标签页只断开订阅。
`queued`、`waiting_tool` 可直接转 `cancelled`，运行中先进入 `cancel_requested`。
取消先取得锁时，完成逻辑按取消收尾。完成先提交时，后来的取消返回既有终态。
遇到 `failed`、`expired` 或 `interrupted`，先读 `error_code`，不要靠重连重复执行工具。

## 事务和故障恢复

- [Worker](../backend/app/services/chat_run_worker.py)在短事务内领取任务，以心跳续租。写入时校验租约，防止旧执行者覆盖新结果。
- 工具等待可挂起再恢复。租约过期后，重排前检查运行时版本、尝试次数、期限和助手生成版本。
- `append()` 批量写 Run 正文与事件。生成中的 Message 最多每秒同步一次，历史列表或导出可能暂时落后。
- `finish()` 同步正式正文与终态事件，失败或停止时可保留部分正文。成功的普通聊天轮次同时登记[记忆扫描](memory.md)。计划消息和导入历史不作为本人新输入提取。
- 扫描由后台按会话顺序消费，扫描结果和待处理记录的移除一起提交。模型抽取另有任务，聊天成功不代表记忆启用。

[消息仓库](../backend/app/repositories/message_repo.py)统一历史、摘要和记忆的顺序。未编号旧消息按时间和 ID 排在已编号消息前。
新序号在会话锁内取持久水位、现存最大值与两个记忆游标的最大值再递增。删除末尾消息也不能复用旧号。
SSE 事件序号只在单个 Run 内有效，不能用于定位会话历史。

## 历史覆盖与摘要恢复

[组装入口](../backend/app/services/chat_context_assembly_service.py)在读取记忆、知识和工具资料前执行[历史预检](../backend/app/services/chat_summary_coverage.py)。
完整历史模式要求有效摘要与其后的原文连续覆盖到当前问题。生成前再次校验会话修订、生成版本和原文。

- 预算够时保留摘要边界后的全部原文。预检按实际渲染成本从最近消息往前计算，给明确选用的资料留出有限空间。仅打开自动模式或工具开关不会单独占用一份资料额度。
- 超限时按完整对话轮次选新的摘要边界。用最近最多五轮的成本中位数估计下一轮需求，与摘要可能增加的部分合计最多预留可用历史空间的五分之一。超长消息无法整轮保留时，由摘要覆盖该轮。
- [摘要服务](../backend/app/services/conversation_summary_service.py)扣除指令、旧摘要和输出预留，再按实际渲染成本选源消息。
- 同步最多一批、至多 48 条。需要多批或分片时交给[重建 Worker](../backend/app/services/summary_rebuild_worker.py)，已有任务可扩展目标。
- [输出校验](../backend/app/services/summary_output.py)检查五节正文、字符和 Token。修正一次仍失败则保留原边界。
- 删除或修改已压缩消息后，回退到未受影响的版本再补齐。无安全版本时从头重建。摘要恢复不会重建长期记忆。

`context_summary_rebuilding` 表示尚未覆盖完整，等后台补齐后重新生成。
`context_summary_rebuild_failed` 时检查模型设置和摘要任务，再从会话入口重试恢复。
仅符合条件的末轮普通 Chat 可在这两种失败后选择「仅用本轮问题回答」。
重生成请求带 `history_mode=current_turn_only`，保留系统指令、本轮问题和授权附件，跳过旧历史、摘要、记忆、知识库和工具。
下一条新问题恢复完整历史模式。

## 配置与预算证据

[部署配置](../backend/app/core/config.py)中的 `PROVIDER_MODEL_TOKEN_LIMITS` 是 JSON 数组。
[能力匹配](../backend/app/services/provider_capabilities.py)按 `provider`、`base_url` 和 `model` 查找 `context_window` 与可选 `max_output_tokens`。
窗口取账户 `model_context_window` 与匹配部署上限中较小者，硬上限 1,048,576 Token。
账户 `max_tokens`、Run 额度和模型限制共同约束输出，预留最多占窗口一半。

### 如何读上下文面板

在聊天的上下文诊断中，先看「预估输入 / 上限」和「输出预留」，再看各来源的「候选」和「保留」。候选是已经选出的资料，可能只覆盖原文件的一部分。保留是实际放入最终请求的资料。两列只估算资料文本，整条请求还包括系统指令、历史、问题、图片和消息格式开销。实际用量以模型服务商返回的数据为准。

[预算规划器](../backend/app/services/context_governance_service.py)从模型窗口扣除输出预留，再给输入估算误差留出空间。保守、均衡、长上下文模式的默认安全余量分别为 15%、5%、2%。例如窗口为 16,384、输出预留为 2,048 时，均衡模式允许输入 13,619 Token。小窗口同样预留余量。字符上限取 4000 与输入 Token 上限乘 8 的较大值。

[后端环境变量](../backend/.env.example) `CONTEXT_INPUT_MARGIN_PERCENT` 留空时使用模式默认值，设置 0 到 40 的整数会统一覆盖三个模式的输入安全余量。设置为 0 时估算误差可能导致上游拒绝请求。`SUMMARY_SOURCE_TOKEN_TARGET` 默认 8192，只控制单批摘要来源。摘要生成仍有单独的长度限制，未用空间可供本轮其他内容使用。

### 资料如何分配

1. 先保留系统指令、当前问题和图片。完整历史模式还会保护有效摘要及其后的连续原文。必要内容仍然超限时返回 `context_budget_exceeded`，不会切掉问题末尾。
2. [附件选段](../backend/app/services/attachment_context_service.py)可以使用扣除必要输入后的剩余空间。记忆、知识库和工具仍受各自的授权与候选限制。材料足够少时全部保留。
3. 有压力时先回收低优先级参考资料。多个本轮优先来源共用[剩余预算](../backend/app/services/context_allocation.py)，先满足需求小的来源，再把余量分给仍能提供内容的来源。字符数和 Token 数同时生效。极小窗口可能放不下所有来源。
4. 附件按相关性重新选段，记忆按完整条目保留，知识库和工具按证据单元保留或标注节选。最终复算实际发送的消息，引用卡片和附件预览按保留结果生成。若候选存在而保留为零，缩小资料范围或拆分问题后重试。

[工具规划](../backend/app/services/tools/agent_planning.py)与最终回答共用本轮模型窗口和计量方式，按各自的实际请求预留输出。规划时还要计入工具定义。受保护的原文限制、当前目标、待决动作和最新回执优先。自动模式检查多个指定引用时，空间允许就先保留各项结构化事实，再分配摘录。历史摘要不会授予工具权限，自动模式仍受累计规划额度约束。本轮选了知识库时，[自动规划器只获知是否检索到候选片段](../backend/app/services/chat_context_assembly_service.py)，看不到知识库原文，回答能否引用还取决于最终保留的片段。

自动规划把原任务、工具定义放在进度、纠错、文件核验提示和观察之前。工具集合等前置内容保持一致时，供应商有机会复用相同前缀。实际缓存命中以供应商报告为准。[离线诊断](../scripts/probe_planner_context.py)用 12 份合成文件对比最后两轮，分别估算输入 Token 和逐条编码后拼接的消息正文公共前缀，不调用模型。

自动规划只精简当前请求。最近调用和 `inspect` 指定的证据优先取得审核允许的摘录。较旧、已核验或重复的摘录可能标记为 `compacted`，保留原 `ref` 和审核允许的文件版本、续读游标等事实。已展示的引用不再重复列入 `index`。需要细节时可用 `observations` 或 `index` 中的 `ref` 请求 `inspect`，仍需通过时效、投影和预算检查。规划摘录省略不代表文件未读，也不会改变原始证据、完成校验或审批状态。设计参考了 [DeepSeek Harness 的压缩说明](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/subsystems/compaction.md)。具体回读边界见[自动规划测试](../backend/tests/test_agent_goals.py)。

如果最近一轮问答放不下，普通和自动规划会尝试缩减可选索引、较低优先级的摘录，再减少次要条目。已选的反馈、指定证据和首要证据保持不变。仍放不下时保留原观察，不拆开问答，也不改动历史记录。这一处理借鉴了 [DeepSeek Harness 的工具结果裁剪](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/compaction/compaction-tool-result-pruner/src/index.ts)和 [Deep Agents 的近期上下文保留策略](https://github.com/langchain-ai/deepagents/blob/a0d4e8c9654b84e019c25752a01e9cdfe023260c/libs/deepagents/deepagents/middleware/summarization.py#L1238)。具体边界见[规划压缩测试](../backend/tests/test_planner_compaction.py)。

检查长任务时，对照[历史覆盖检查](../backend/app/services/chat_summary_coverage.py)和实际发送的输入。记录摘要覆盖到哪里、最近保留了哪些轮次及哪些资料被裁剪。早期上下文有缺口时先走摘要恢复。保留的必要内容本身已超窗时，缩小目标或输入范围再试。

设计参考了 [Anthropic 的上下文工程实践](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)中按需选择资料和压缩旧历史的做法，以及 [LangChain 摘要中间件](https://github.com/langchain-ai/langchain/blob/master/libs/langchain_v1/langchain/agents/middleware/summarization.py)将触发条件与保留目标分开的实现。本项目的分配算法和默认余量见[分配测试](../backend/tests/test_context_allocation.py)及[窗口边界测试](../backend/tests/test_context_budget_boundaries.py)。

## 知识库回答如何核验

普通快速聊天只选知识库时，若本轮没有工具、附件、技能、已注入的长期记忆等其他证据，且所选库都提供了完整可核对的片段，[审核器](../backend/app/services/agent_answer_review.py)先核对引用。标签全部来自最终提示才可免去额外的模型审核。严格模式、旧索引缺文档版本、父子块扩展、证据裁剪或标签有误时仍需模型审核。修订后的回答会再次审核。

[结构化补全](../backend/app/services/structured_output.py)只请求一次，支持 JSON 对象模式的兼容端会收到相应参数。服务端用 [jiter](https://pypi.org/project/jiter/0.17.0/) 检查完整对象和重复键，再由 Pydantic 严格核对类型和字段。模型拒答、响应截断或审核结论与修订冲突时，草稿不会公开。局部修改须在同一份原稿上唯一定位，且不能重叠。修订后复核另计一次请求。

回答下方会提示仅核验了引用标签、模型已复核或模型已修订并复核，缺少复核信息的旧回答会注明无可确认的模型复核记录。

查看 Run 快照或 SSE 的 `citation_audit`。其中 `status=passed` 表示引用标签可用。`answer_review_status=citation_only`、`support_checked=false` 表示没有另请模型检查结论是否得到原文支持。重要结论请打开引用对照原文。已由模型审核的回答标为 `passed` 或 `revised`。

可免审的知识片段在调用前和提交时[重新核对](../backend/app/services/knowledge_read_runtime.py)归属、索引代次、文档版本及正文，来源随正式回答一同发布。取消后不会展示草稿。若看到 `knowledge_scope_changed`，请重新确认所选资料再提问。

## 跟进判断的请求与用量

[持续跟进](architecture.md#持续跟进如何结算)使用单独的结构化判断。支持的端点使用 JSON 输出，例如 [DeepSeek 的 JSON 模式](https://api-docs.deepseek.com/zh-cn/guides/json_mode/)。未知兼容端与 Anthropic 仍由提示约定输出格式。首答需修复时可能多一次计费请求。

排查时查看 `ChatRuntimeMetric.stats_json`。有修复需求时，`followup_issue` 为首轮问题类型，`followup_repair` 记录修复或跳过原因。`followup_requests` 和 `followup_usage` 只统计当前 Worker 执行的判断请求，不含公开检索的规划调用。每一请求都报告了相应字段才汇总为 `provider_input_tokens` 或 `provider_output_tokens`。进度中 `estimated=true` 的数字仅供估算。中断或接管前的用量可能缺失，不能按零费用计算。实际费用以供应商账单为准。

## 验证与排查

- 回答遗漏早期约束时，核对 `history_coverage`、`summary_repair_status`、`summary_remaining_backlog`，再查看摘要来源和原文。
- 资料未被采用时，核对 `model_context_window_source`、`budget_reserved_output_tokens`、`prompt_preferred_reference_layers` 和各层实际保留量。检索命中只证明找到候选。
- 回答中断时区分模型输出上限 `output_token_limit`、审核额度 `answer_review_budget_exhausted` 和存储额度 `output_budget_exhausted`。
- 在测试会话中断开 SSE，再按旧游标恢复。检查正文无重复、停止后刷新仍为同一终态，并比对 Run 与正式消息。

在已安装依赖的 `backend/` 下执行以下回归。未配置隔离测试库 `TEST_POSTGRES_URL` 时，摘要生命周期集成测试会跳过。数据库并发与通知另见 [PostgreSQL 用例](../backend/tests/test_chat_runs_postgres.py)。

```bash
python -m unittest -q tests/test_chat_runs.py tests/test_context_budget_boundaries.py tests/test_context_summary_lifecycle.py tests/test_summary_output.py
```

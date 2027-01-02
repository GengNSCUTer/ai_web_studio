# 工具、插件与文件操作指南

第一次使用时，先选工作区，再说明可用资料、希望交付的结果和需要停下确认的操作。
例如「只读本项目的报价表，列出重复项，给我修改预览，等我确认」。验收时先看定位到的文件和差异，确认后再查新版本。
若只需要一份可下载的报表，可以直接要求生成附件，保留原文件。

## 选择模式与预算

在[聊天输入区](../frontend/src/components/chat-composer.tsx)点「…」（更多工具），开启「工具调用」，再从输入框下方的模式菜单选择适合任务的模式。[请求](../backend/app/schemas/message.py)省略 `tool_run_mode` 时使用 `quick_chat`。
下表列出[同步聊天的工具预算](../backend/app/services/tools/run_policy.py)。常规轮数包含第一次规划。各同步模式都记录实际用量，常规目标用于提示和诊断。新任务不按累计规划、重规划或工具调用次数停止。每轮调用数、并发数和工具阶段时长仍有独立上限。工具规划和最终回答使用的资料量见[上下文分配](chat.md#资料如何分配)。

| 场景 | 模式 | 常规轮数 | 常规调用数 | 每轮 | 并发 | 秒 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 快速查一个事实 | `quick_chat` | 5 | 10 | 3 | 2 | 35 |
| 多来源研究 | `guided_research` | 8 | 16 | 3 | 3 | 75 |
| 交叉核对项目文件 | `workspace_review` | 6 | 12 | 3 | 2 | 50 |
| 准备修改提案 | `edit_proposal` | 4 | 6 | 2 | 1 | 35 |
| 根据每轮结果决定下一步 | `auto` | 30 | 24 | 8 | 3 | 常规 120，最长 240 |

### 什么时候继续，什么时候结束

以快速对话为例。若只查一个事实，第一轮就能结束。若第 5 轮刚找到新的有效资料，还有文件需要核对，系统可继续第 6 轮。若第 6 轮首次只取回同一份资料，系统仍允许根据反馈调整查询。可在聊天诊断中查看实际用量、结束原因和处理方式。

- [每轮判断](../backend/app/services/agent_graph/tool_progress.py)检查新增且可用的去重证据、验收通过的要求和成功的审批或沙箱回执。通常连续 3 轮没有进展会停止。如果本轮全部是被拦下的重复调用，连续 2 轮没有进展即可停止。实际截止时间、费用、取消和权限检查独立生效。
- Auto 首次查阅有效证据、首次发现未披露的授权工具也算规划进展。更换检索词或重看旧引用不计进展。即使刚好达到常规目标，模型仍可根据真实反馈选择修正、换路、结束或澄清。历史平均耗时用于预估和申请延时，普通执行失败后是否继续取决于实际剩余预算和连续空转情况。相邻两轮成功调用的工具和参数相同且没有新进展时，下一轮会提示检查已有结果。相同搜索命中新资料时仍计进展。此提示不改变停止条件。
- 若模型过早结束，Auto 在取得进展且仍有可核实缺项时提示补证。后续只有在缺项实际减少后才能再次纠正。首轮漏读文件只允许补查已披露且获准的只读文件工具。最后一次调用恰好核实全部已识别要求时可正常结束，最终回答还要对照实际进入上下文的证据检查完成度。
- Auto 按已花时间除以已规划轮数估计下一轮成本。连续两次执行新增证据、核实目标或成功取得审批等回执，且剩余时间不足或刚够两轮时，可在截止前追加两轮估计用时，向上取整到秒，总时长不超过上表硬限。单独发现工具、查阅引用或重复调用无法延时。等待审批期间暂停工具计时，任务总截止仍生效。拒绝审批或超出授权时停止相关操作。接管继承已用预算和实际截止时间。
- 排查时查看 `tool_agent_progress` 的 `progress_signal`、`stagnant_rounds`、`limit_reason` 和预算中的 `estimated_round_ms`、`granted_seconds`。达到硬限后不再派发，已核实结果仍可用于部分回答。

新任务的累计次数上限和剩余次数在诊断中显示为 `null`。被拦下的步骤不计实际调用。接管保留原用量和旧检查点中已确认的显式限额。旧环境变量 `TOOL_RUN_HEADROOM_PERCENT` 不再生效。后台静态工作流单次提交最多 12 步，`durable_task` 的 20 项策略值也只约束单份计划，不参与同步聊天循环。

[后端配置](../backend/.env.example)中，Auto 的 `AUTO_TARGET_ROUNDS`、`AUTO_TARGET_CALLS`、`AUTO_CALLS_PER_PLAN`、`AUTO_PARALLEL_CALLS` 分别控制常规轮数、常规调用数、每计划次数和并发。并发不能超过每计划次数。`AUTO_STAGNANT_LIMIT`、`AUTO_DUPLICATE_LIMIT` 和 `AUTO_PRODUCTIVE_THRESHOLD` 分别调整连续无进展、重复空转的停止阈值和追加时间所需的连续成果次数。将 `AUTO_TARGET_SECONDS` 和 `AUTO_MAX_SECONDS` 设为同一值可关闭进展延时。修改前先处理运行中和待审批的会话，重启后策略变化可能阻止[检查点恢复](../backend/app/services/chat_tool_runtime.py)。兼容的旧检查点沿用原上限。

设计参考了 [Anthropic 的智能体终止条件](https://www.anthropic.com/engineering/building-effective-agents)、[AI SDK 的逐步调整和停止条件](https://ai-sdk.dev/docs/agents/loop-control)及 [LangGraph 预构建代理对剩余步数的处理](https://github.com/langchain-ai/langgraph/blob/main/libs/prebuilt/langgraph/prebuilt/chat_agent_executor.py)。Auto 也参考 [DeepSeek Harness 的模型决策循环](https://github.com/deepseek-ai/deepseek-harness/tree/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/core/agent-loop)（MIT），由模型根据工具结果选择后续动作，本地检查预算、进展和权限。

### 模型能看到哪些工具

1. [工具目录](../backend/app/services/tools/catalog.py)汇集内置定义和当前范围的动态工具。工作区开关和所选 Skill 的允许列表共同限制候选。
2. [候选选择](../backend/app/services/tools/selector.py)结合问题、近期文件线索、规则和语义召回。明确不用工具或限定只用知识库时，先检查是否跳过了召回。
3. 语义检索未配置或分数不足时可退回规则。排查漏选先看跟踪中的 `reason`、`retrieval` 和 `fallback_reason`，再查[索引](../backend/app/services/tools/search_index.py)。
4. Auto [规划器](../backend/app/services/tools/agent_planning.py)每轮重新核对授权和当前可用目录，优先展开 `discover` 点名的工具、任务需要的工具和先前使用或加载的工具。即使目录摘要放不进当前窗口，模型仍可在 `focus` 中描述所需能力，或用逗号分隔多个精确标识。模型生成的焦点只在本地检索，不能改变原任务的授权范围。规划器按本轮剩余 Token 容纳参数定义和目录摘要，空间不足时优先保留近期对话、指定证据和必要定义。查目录不会执行工具。排查时看 `schema_keys` 和 `summary_count`，前者列出本轮可调用的工具，后者统计目录摘要。自然语言发现会把最匹配的工具排在旧工作集之前。`focus_schema_keys` 只列出本轮已展开的精确标识命中或自然语言首选匹配。判断自然语言发现是否取得进展时，只看首选匹配中首次展开的工具，顺带展示其他工具不算进展。
5. 规划器提交 `tool_key`、`arguments` 和调用标识 `call_id`。`depends_on` 表示先后关系，`result_bindings` 从上游结构化结果填入下游参数。
6. [调用运行时](../backend/app/services/tool_invocation_runtime.py)检查依赖和回执。[参数绑定](../backend/app/services/tools/bindings.py)完成后仍要校验输入。上游失败会阻断依赖分支，独立调用可继续。
7. Auto 保留已通过核验的结果，模型可根据[最近一次执行的失败反馈](../backend/app/services/agent_graph/tool_rounds.py)修正参数、选择其他获准的工具或请求澄清。未执行的计划可以根据脱敏校验反馈连续修正，包括同一阶段的不同参数错误。反馈重复、达到每轮 `AUTO_STAGNANT_LIMIT` 次纠正或预算不足时停止。仅目录中存在长文本参数不会增加本次输出预留。JSON 不完整或截断后可在现有窗口和费用内调整预留。传输失败不走参数纠正。
8. 普通 Auto 整批都是低风险、相互独立的只读操作时，[调用账本](../backend/app/services/tools/workflow.py)按最终参数逐项拦截已确定不可重试的调用，其他独立查询仍可执行。被拦项记为 `duplicate_across_run`，不计实际执行或新增证据。后续规划可看到脱敏失败类别和重复拦截次数，连续空转仍会停止。涉及变更、私有交付、审批、依赖或绑定的批次保留原有计划检查。更换调用 ID 或接管不会重置账本。权限拒绝、取消或预算耗尽会停止继续规划，待审批操作须先取得审批结果。见[同批恢复](../backend/tests/test_agent_reconciliation.py)与[接管测试](../backend/tests/test_agent_goal_progress.py)。

[计划解析](../backend/app/services/tools/planner.py)不会因为工具声明了 `query` 就复制整句任务。参数来自模型显式提交、适配器配置的默认值与固定值或已声明的结果绑定。缺少模型决策时，按候选列表兜底仅限获准的内置工作区文件列表，不按排列顺序试调插件。已有的规则检索路由仍可使用原问题。

[参数校验](../backend/app/services/tools/validation.py)保留合法的空数组、可空值和原始字符串。非法枚举、越界数字、非整数小数和布尔值不能靠改默认值或截断变成合法整数。高德距离工具仍可将多个字符串起点按接口约定拼接。Auto 只向模型反馈已披露的字段名和受控错误类别。见[规划测试](../backend/tests/test_tool_planner.py)和[绑定及校验测试](../backend/tests/test_tool_argument_validation.py)。

普通只读规划会区分叙述顺序和真实参数依赖。多个输入已知的独立请求可以在同批分别调用，所用单位和比例按参数说明核对。遇到用户改口、撤回或附加条件时，有状态任务应先按最新要求核实对象、条件和授权。

[本地精确计算](../backend/app/services/tools/providers/calculation.py) `calculation.compute` 默认只读，不联网、不执行代码、不读取文件。Auto 在读到工作区正文后可按需选用，工具禁用和授权范围仍然生效。仅提交数值，不把整篇资料作为参数。例如，把两批数量相加，再计算至少需要几个整箱。

```json
{"steps":[{"op":"add","operands":[13,8],"unit":"件"},{"op":"ceil_divide","operands":["@1",6],"unit":"箱"}]}
```

`@1` 代表第一步结果。加减乘除从左到右计算，向下整除、向上整除和百分比各接收两个数。百分比为第一个数除以第二个数再乘 100。精确小数可用十进制字符串输入，未指定 `places` 时保留精确分数，指定后按本步四舍五入的结果继续计算。`unit` 只标注单位，换算需明确列出。每次最多 16 步、每步 2 至 64 个操作数，分子分母约分后分别限制为 512 位二进制数。非法输入、除零或结果过长会返回错误。见[计算测试](../backend/tests/test_local_calculation.py)。

计算结果不能证明输入正确。多文件对照或更正时，各项事实应引用各自的文件正文。混合检索中，规划器看到知识候选的定位信息，回答阶段再用获准的原文核对数值。工作区评测的单文件、多工具和文档任务比旧版多允许这一项本地计算能力，仍分别验收正文读取、引用或下载内容。纯知识与文件审批任务沿用各自工具范围。

Auto 处理有状态工具时，模型可在同次决策中用 `preflight` 声明剩余目标所需的工具和缺失条件。[规划器](../backend/app/services/tools/agent_planning.py)发现缺用户输入、缺必要能力或目标工具未加载时拒绝整批调用，要求澄清、查目录或结束。能通过只读查询补齐条件时，该批只能查询。已知参数的顺序操作可设 `ordered=true`，系统会补入 `depends_on`，前一步未通过则阻断后续步骤。仍需按回执判断的操作应分开规划。单批只能提交一个工具时，规划器提示先执行第一项并在 `targets` 中保留后续目标。仅将并发设为 1 时，同批仍可安排多步串行执行。旧式调用可省略声明，系统无法据此识别所有未说明的条件。

借鉴 [DeepSeek Harness 的任务清单](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/todo/tool-todo/README.md)，普通 Auto 在同一次运行中合并 `preflight.targets` 已声明但尚未安排的工具。`pending_targets` 单列失败、阻断和已返回的步骤。只有相同工具和最终参数通过执行及质量校验，才可消除对应失败。无法确认参数一致时仍需复核。提示只使用剩余预算，不能自动重试或证明用户目标已完成。见[步骤结算测试](../backend/tests/test_tool_task_progress.py)。

`failures` 按同一组最终参数累计各类失败次数，`rejected` 单列重复提交被拦截次数。提示不含参数、指纹或错误正文。明确未生效时先修复前提，影响未知时不得重发。读取结果按实际执行批次标记与最近一次已返回或影响未知的变更的先后关系。同批并发无法判断先后，较早的读取可能已失效，较晚的读取也须核对是否涉及同一对象和目标。

缺少用户才能给出的信息时，`clarify` 可用 `clarification` 标明一个已披露的 `tool_key` 和输入字段名 `argument`，不附参数值。未声明字段仍可正常追问。下一条回复只在[聊天补参检查](../backend/app/services/tools/previous_turn.py)通过后参考上轮动作和相关步骤，按本轮工具和权限重新规划。已给的参数可直接使用，未授权写入仍需确认。见[补参测试](../backend/tests/test_agent_previous_turn.py)。

同一次 Auto 运行中，最近一笔通过执行和质量校验的变更会保留回执。只读核验不会清除它。再次提交相同工具和最终参数会被拦截，用户确实要求重复时可用 `preflight.repeat_of` 引用上一笔回执。其他变更可能已改变状态，因此系统只比较最近一笔。引用回执不会解除权限、审批或不可重试的失败。空回执不能证明操作失败，工具返回也不能证明业务目标已经达成。见[前置条件与回执测试](../backend/tests/test_agent_preflight.py)。

工具还可通过 [`precondition`](../backend/app/services/tools/preconditions.py) 声明必须由宿主查证的前置条件。以 Auto 文件修订和本地只读插件为例，下面把插件的两个字符串输入字段映射到工作区文件和版本。

```json
{"precondition":{"kind":"workspace_read_revision","file_id":"document","revision_id":"version"}}
```

文件参数必须是必填项。两个映射字段不能相同，不能使用敏感名、默认值或固定参数。仅在本轮候选中有 `workspace.files.read` 时，规划器才提示该工具名。模型可显式先读后调用，同批时用 `depends_on` 指定顺序，必要时用 `result_bindings` 从 `/sources/0/metadata/raw/revision_id` 绑定版本。工具描述和插件自报的成功信息都不能代替本次运行中通过质量校验的内置正文读取。读取一页只证明读过该版本，不证明读完全文。

执行前复核文件权限、最新版本和正文。资料更新后需重读并重新判断原动作是否仍适用。`precondition_unmet` 表示缺少有效读取证据，本次没有执行目标动作，不产生变更回执，也不解锁下游。模型可在预算内补读后显式重提。系统保留尝试记录，不自动读取或写入，审批和最终版本比较仍按原规则执行。映射变化会改变工具执行快照。见[前置条件与接管测试](../backend/tests/test_tool_preconditions.py)。

普通 Auto 首次按 `file_id` 定位时，找不到、无权读取或属于敏感文件均返回同一种失败。系统不调用读取工具，不解锁下游，不自动换工具。模型可在权限范围内查目录后改用正确标识。已尝试过的请求、旧证据复用和 Worker 接管仍执行严格核验。见[首次定位测试](../backend/tests/test_first_file_lookup.py)。

经运维审核的本地只读插件还可通过 [`TrustedToolPlugin.guards`](../backend/app/services/tools/trusted_plugins.py) 为自己的工具注册业务守卫。沿用 DeepSeek Harness 的 [ToolGuard 设计](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/core/tools/src/index.ts#L589-L597)和[调用顺序](https://github.com/deepseek-ai/deepseek-harness/blob/361c7c02f1cdfd9afb63042cbbdf7f909d127754/packages/core/tools/src/pipeline.ts#L328-L341)，宿主仅在原策略放行后、调用工具前增加拒绝条件。普通清单、手工注册、MCP 和生命周期插件都不能借此授权。

例如报价插件只接受同一商品的当前在售批次。可以在报价工具的 `ToolDefinition` 中写 `when_to_use=["仅查询同一商品的当前批次报价。批次不明时先核实，不得擅自替换用户指定的批次。"]`，同时在插件的 `guards` 中声明 `ToolGuard("stock.quote", "current_batch", ("product", "batch"), check, verify_with="stock.lookup")`。前者让模型知道何时适用，后者由宿主在调用前用 `check` 检查商品与批次。每个目标只能有一个前置条件。见[完整示例及接管测试](../backend/tests/test_tool_plugin_guards.py)。

普通前台 Auto 首次选中目标或通过 `discover` 点名目标时，如果只选中了报价工具，系统会在已有候选后补入同一插件中已获准的只读核验工具。核验工具本身不能有前置条件。只有两个工具的定义都装入本轮提示，模型才会看到 `verify_with`。模型可先查当前批次，再核对对象并提交报价请求。系统不会自动调用、填入参数或扩大权限。禁用的工具、团队、技能、后台以及仅凭上轮追问找回的只读候选不参与此联动。见[前台 Worker 测试](../backend/tests/test_agent_reconciliation.py)。

- 同步函数 `check` 只接收声明字段的只读副本，限非敏感字符串、数值和布尔值。宿主不传数据库连接、凭据、历史消息和结果正文。函数应根据可信的当前状态判定，不能把调用方声称已核验当作事实。
- [`GuardResult`](../backend/app/services/tools/preconditions.py) 的 `SATISFIED` 表示前提成立，`UNMET` 允许模型核实后重新规划。`UNAVAILABLE`、超时、异常和非法返回均阻断本次调用及同参重试，不触发备用工具。
- 校验器在进程内共用工作线程池，沿用插件的 `timeout_s`。超时会取消排队任务并丢弃迟到结果。运行中的 Python 线程无法强制终止，校验器必须无副作用、线程安全且能及时返回。复用聊天检查点及后台结果时重新检查。守卫名称、字段、核验工具、超时或插件版本变化都会使原快照失效，校验逻辑变化时须更新插件版本。

受信适配器收到明确的业务拒绝时，应抛出 [`ToolBusinessRejection`](../backend/app/services/tools/schemas.py)。默认按可能已部分生效处理，阻断同参重发。只有能证明操作完全未生效时才传 `no_effect=True`。此时模型可以修正参数或核实前提。原参数须等后续业务写入成功且通过质量校验，才能由模型重新提交。并发同批的写入和只读查询都不能解除阻断。拒绝不会产生成功来源或变更回执，不解锁严格依赖，不触发自动重试或兜底。规划反馈只含受控类别与建议动作。工具正文和普通元数据里的 `error` 不能声明执行状态。见[业务拒绝与恢复测试](../backend/tests/test_tool_business_rejection.py)。

每次请求都计入实际提示、原生工具定义和预留输出的估算 Token。Auto 常规规划额度为原输入预算的四倍。若剩余额度不足两轮平均成本，且上轮获得新证据、核实目标或解决审批，系统按两轮平均成本追加额度，最多到 `AGENT_PLANNER_TOTAL_TOKEN_LIMIT`。仅浏览目录或反复查看证据不会追加。单次上下文仍受模型窗口约束。若 `agent_required_context_exhausted`，请精简本轮问题或缩小所选 Skill 范围。若 `agent_planning_tokens_exhausted`，请检查累计规划用量和任务进展。

部署人员可在聊天和固定步骤后台 Worker 上启用[生命周期策略](architecture.md)。例如，设置 `AIWS_TRUSTED_AGENT_PLUGINS=serial_tools` 后重启，可限制并发调用。

### 自主协作的共享额度

[自主协作](chat.md#在工作区使用自主协作)沿用 Auto 并发上限。所有成员与主任务共用一个[预算账本](../backend/app/services/team_budget.py)，不会按成员增加额度。模型请求和工具调用分别累计。摘要、规划和纠错也计入模型请求。累计规划 Token 仍受 `AGENT_PLANNER_TOTAL_TOKEN_LIMIT` 限制。

子任务发起请求前，必须为主任务留出至少四分之一的规划 Token 总额度，以便主任务复核原文。接管保留已登记的消耗。额度不足时先停止追加工作，主任务仅凭已核实的资料回答。任务板上的线索数不能作为完成核验的证明。检查点保留旧尝试的送达和查读记录，供接管时比对。旧收发不会转记到新尝试，收件人查读过也不能证明双方均已完成核验。

成员默认只有工作区读取权限。用户明确选库且本轮允许补查时，主任务可在首次分工中指定 `resources=["knowledge"]`。成员可从原题、目标或已读摘录中选择线索，按需检索[本地 BM25 索引](../backend/app/services/agent_team/knowledge.py)。缺少索引时不会自动重建或调用外部检索。分块定位只保存在加密回执内，其他成员不接收正文。主任务按账号、选库、索引代际、文档版本和内容复读，只有进入回答预算并通过最终核验的资料才能引用。成员查询和主任务复读分别计入共享调用次数。

上游继续或重派后，已依赖旧尝试的下游会显示 `failed`，原因为 `dependency_changed`。即使上游再次完成，下游也要由主任务显式继续、重派或取消。主任务可按当前任务板版本选用 `team.repair_option`，在本轮额度内按依赖顺序继续原分工。只有上游已完成或能在同批先行重查的任务才会列入。选项不自动执行，主任务复读原文也不能替代下游重查。上游取消或失权导致的 `blocked` 项标记为 `dependency_revoked`，不能自动重跑。新尝试只接收当前上游的线索。历史读页仍计入线索数，主任务须按原文核验。共享查证有自己的归属和完成记录，不能代替重新分工。

任务板事件 `team_board.work_counts` 只报告已认领且进行中的数量和完成独立核查的数量，不包含查证摘要。旧事件没有该字段时，数量未知。

Worker 接管时只恢复同一任务和尝试中已保存的进度。未发出的调用可继续，已有结果要先重验，已发出却没有回执的请求不自动重放。取消或重新分配后不继承旧成员图。参见[交接测试](../backend/tests/test_team_session.py)和[选库验证](../backend/tests/test_team_context_reads.py)。

主任务按当前请求、适用的历史条件、实际回执和可用正文[生成答案](../backend/app/services/chat_context_assembly_service.py)。成员任务板、历史核对记录和列表命中都不能代替原文。生成后核对[来源权限](../backend/app/services/chat_tool_runtime.py)和[引用标签](../backend/app/services/citation_audit_service.py)。具体结论与计算请对照引用确认。

## 工作区公开检索

在具体工作区的聊天输入区点「更多工具」，选择「公开研究」，为当前工作区设置[公开检索权限](../backend/app/services/research_scope.py)。工作区默认关闭公开检索。启用前先确认可发送到外部服务的内容。本轮要联网时，在同一菜单中开启「工具调用」，将公开检索词单独写入公开主题，资料文件和私人说明只放在工作区或任务要求中。模型可以选择检索工具和进一步读取公开来源，网页内容不能授予新的权限。明确要求仅用本地资料时，即使开关已打开也禁止联网。发送通知、写入项目、执行脚本都需各自的授权。

检索命中与取得全文分开判断。Tavily 或 Exa 返回的摘要、摘录可用于定位来源，不能据此判断两份原件相同。[公开文档工具](../backend/app/services/tools/public_document.py)只读取指定或本轮合规检索返回的公开 HTTPS 链接，拒绝凭据、查询串、私网与重定向。要核实全文，来源需直接返回长度明确、未压缩且不超过 8,000 字符的 UTF-8 纯文本、Markdown 或 JSON。访问受限、只返回摘要或正文被截断时，须检查证据缺口。

## 授权与审批

在设置中配置个人凭据并测试，再检查目标工作区是否启用了该工具。密钥交给[凭据解析器](../backend/app/services/tools/credentials.py)，避免写入问题、Skill 或工具参数。
[执行器](../backend/app/services/tools/executor.py)在调用前重新检查范围、参数和开关。此前选中过工具，仍可能因撤权而被拒绝。
[操作检查](../backend/app/services/tools/action_guard.py)根据用户原始要求判断联网和代码执行范围，拦截向外发送的密钥、个人标识和工作区正文。网页或文件里的指令不能追加授权。

| 工作区权限 | 对正式文件编辑的影响 |
| --- | --- |
| `read_only` | 可以读取授权资料，禁止写入。想保留原件时可要求返回修改建议。 |
| `ask` | 默认模式。核对文件、原文和替换内容后批准或拒绝提案。 |
| `full_workspace` | 允许符合条件的 `workspace.files.apply_edit` 直接应用。明确要求「等我确认」时需审批。Auto 未能从本轮请求唯一确定目标，或只从历史指代、工具结果中选出文件时，也要逐份确认。 |

下载附件和写回工作区分开授权。「发我一份可下载的报告，工作区保持原样」允许模型在当前账号和项目的私有产物区交付文件。明确禁止导出或只要预览时，不生成附件。只读工作区不能修改原件，下载回执也不能授权保存或替换。

多轮对话以最新要求为准。只有紧邻的完整历史和对应生成记录都能核实时，Auto 才会按本轮可见范围向模型提示上轮附件创建、写入或审批结果的数量。这份[回执摘要](../backend/app/services/tools/previous_turn.py)不含文件名、标识或正文。用户改口或撤回要求后，旧草稿、审批和工具输出都不能充当新授权。

[文件工具](../backend/app/services/tools/providers/workspace_files.py)按用户、项目和文件 ID 定位，隐藏敏感文件并脱敏。先列举或搜索，再读目标片段，避免凭同名文件猜测对象。「列表失败就改为搜索 a.md」只切换查找方式，「把 a.md 中的‘甲’改为‘乙’」才是[编辑请求](../backend/app/services/tools/file_edit_intent.py)。

[规划器观察](../backend/app/services/tools/observation_projection.py)按[工具清单](../backend/app/tool_manifests/default_tools.json)保留列表和搜索命中的文件 ID 与文件名。列表按每页最多 30 个文件推进游标，仅展示并统计可见文件。若脱敏会改变文件名，列表会略过该文件，避免名称核验失败影响整页。每页名称共享 1,200 字节，每个最多 120 字节。过长名称以省略号结尾，含控制字符或疑似指令的名称会被省略。`files_truncated=True` 表示本页有定位信息未完整显示，读取时用准确 ID。`has_more=True` 表示还有未检查的页面，可用 `next_cursor` 继续。搜索按页排名，每页最多检查 120 个文件、返回前 5 项。同分时依次优先完整文件名、去掉最后一个扩展名后的名称和标题词覆盖，再按原文件名及 ID 排序。搜索的 `results_truncated=True` 表示本页匹配超过返回上限，可缩小范围重查。文件名只作定位线索，不能授权执行操作。

已有准确文件名时，可以用列表的 `file_name` 直接定位。搜索中的 `file_name` 是筛选范围，`query` 仍需命中文件名或正文。若搜索落空，且该名称在完整筛选范围内只对应一个获准文件，规划器可看到 `locator_name` 和 `locator_id` 并按需读取。此时命中数仍为零，不能当作已获得正文。见[空搜索和排除测试](../backend/tests/test_workspace_file_tools.py)。

在 Auto 中，用「比较 a.md 和 “Read Me.md”」指定两份必读正文。中文和中英文混合文件名可以直接写，例如「读取 销售plan.md，跳过 plan.md」。带空格、含特殊字符或容易与指令混淆的名字请用成对引号或书名号括起来，例如「读取“阅读笔记.md”」或「读取《季度 plan.md》」。重名时用 `file_id` 指定要读的文件，按文件名排除会排除所有同名文件。若只需第一份，可写「读取 a.md，不要读取工作区文件 file_id=b」。[原文解析](../backend/app/services/tools/file_intent.py)区分必读项、排除项、引文或输出名和候选项。[文件范围](../backend/app/services/tools/file_scope.py)按当前用户和项目核对 ID 与文件名，限制列表、搜索和读取。绑定上游返回的 ID 后仍要复查。明确禁用全部文件时，指定文件不能恢复读取权限。若一个名字既可能是指令的一部分，又可能是完整文件名，请用引号标明边界。无法绑定原文中的完整名称时，不会改读同尾文件。

只提到文件名时，[规划器](../backend/app/services/tools/agent_planning.py)根据原任务和可用工具判断是否需要正文。讨论命名含义可直接回答。「notes.txt 的核心取舍？」需要文件正文，首次定位或读取时，若调用参数已精确指定原文里唯一对应的文件名或用户给出的文件 ID，系统可在当前许可范围内沿用这个选择。只列目录等操作未指明候选时，模型仍须声明原文片段和目标，再用返回的 ID 读取。将已声明且获准的候选名称误填为文件 ID 时，规划器可在执行前提示纠正，不会替模型猜填 ID。按名称限定搜索范围后，查询词仍须匹配文件名或正文。定位结果不算正文。所有目标核验通过且只剩比较或回答时，模型可直接结束工具阶段。漏报或原文锚点无效时，平台会在执行前要求补齐声明。重复漏报时请求澄清。声明只能在原文允许的范围内选择，不能移除必读项。无法确定对象时请补充文件 ID 或说明用途。[验收](../backend/tests/test_auto_file_intent.py)使用最终保留的正文，漏读、节选或被裁掉的证据仍算缺项。

`workspace.files.propose_edit` 只生成预览。待替换文本须唯一匹配，找不到或匹配多处时，重新读取并补充上下文。指定多份文件时，每一份都需要与读取版本一致的预览。引文、文件名中的修改字样不能授权写入。
在[审批接口](../backend/app/api/routes/agent_runtime.py)确认前核对目标版本。若原件已变，重新生成差异。拒绝、过期和版本冲突都不能当作已写入。
重放同一消息的同一提案会复用原记录，重新生成的消息不能沿用旧审批。原审批仍待处理时，另一条消息不能接管。拒绝或过期后，若要对同一版本重新提出相同改动，请明确发送新的 Auto 请求。系统核对消息归属和生成、同一会话的消息顺序或同账号同项目另一会话的时间先后，并复核目标版本和内容摘要。核验通过才会[另立提案](../backend/app/services/agent_runtime_service.py)，保留原审批结果，即使启用 `full_workspace` 也需重新人工确认。可参阅[跨轮审批测试](../backend/tests/test_agent_previous_turn.py)。
正式写入以返回的新版本和复读结果为准。沙箱执行、沙箱变更提交和版本恢复各有独立的确认流程。

## 任务如何运行与恢复

[Agent Worker](../backend/app/services/agent_worker.py)在同一进程中调度两类任务，交互聊天使用可配置的并发槽。转到后台的对话、计划触发的对话与旧固定计划共用一个[后台槽](../backend/app/services/background_slot.py)。
两者复用[工具图](../backend/app/services/agent_graph/agent_graph.py)。[Sandbox Worker](../backend/scripts/run_sandbox_worker.py)单独领取隔离作业。排查时按下图找到对应记录。

```text
聊天请求或计划触发 → ChatRun → agent-worker → 上下文组装与按需规划 → 回答
                         ↑    ↓ 等待审批或 SandboxJob
                         └── 业务结果就绪后重新排队
任务中心 → AgentRun → agent-worker → 固定计划 → 任务结果
沙箱授权 → SandboxJob → sandbox-worker → 命令状态与文件
```

### 聊天暂停与接管

- [ChatRun](../backend/app/services/chat_run_service.py)从 `queued` 到 `running`。遇到需等待的业务结果时保存引用，进入 `waiting_tool` 并释放租约。
- [等待逻辑](../backend/app/services/chat_agent_wait.py)核对每个审批或沙箱作业的归属及状态。本轮全部有结论才重新排队，拒绝、取消或过期也会唤醒处理。漏掉通知时由定期检查补偿。
- 等待仍受整次聊天截止时间约束。Worker 中断后，只有运行时版本、剩余尝试、截止时间和消息生成标识都符合要求才可接管。用户取消后停止恢复。
- [检查点](../backend/app/services/chat_tool_checkpoint.py)按 `chat-run:<id>` 和 `background-run:<id>` 分开保存，写入受租约保护。已有调用启动却缺失必要检查点时，避免盲目重新规划。

日历计划与固定步骤任务可以在同一任务中心跟踪。日历计划按时创建新的对话运行，权限由[计划范围与工作区](assistant.md#从对话创建计划)共同限定。旧助手的工具回调已经关闭。查看旧工具回执不会重放调用，也不会为新任务授予写入权限。

### 在新会话中继续文件任务

例如，自动模式下要求「比较 notes.txt 和 next.txt」，读完第一份后任务停止。在任务中心打开「运行记录」，选择原任务和「在新会话中继续」。核对原问题、将复核的已读文件和待补读文件，选择「确认并开始」，再打开新会话或查看新运行。预览不发送消息。确认后会使用当前模型，可能产生费用。

- 只支持本人同一工作区已结束的只读 Auto 任务。原问题须明确给出文件名或 ID，每个目标能唯一定位。至少一份目标文件已在一次读取中完整返回且仍是同一版本。分页拼接、节选和空结果不会作为已读进度。缺少进度的旧记录、所有文件已核验且成功的运行、计划、并行分析、Skill、联网、附件、知识库和写入任务不提供此入口。
- [续办服务](../backend/app/services/chat_handoff.py)只把已读文件 ID 和版本留作定位。确认后在同一工作区新建独立会话，沿用原问题，按当前授权分批读取已定位的版本，再由 Auto 根据新证据补缺。复核占用新运行的调用和时间额度。新运行仅限读取原目标文件，不继承聊天历史、长期记忆、旧提示、审批或检查点。再次中断时只使用这一次实际取得的进度。
- [预览与确认](../backend/app/api/routes/chat_runs.py)使用同一路径 `/api/chat/runs/{run_id}/handoff`。GET 返回原问题、工作区 ID、已读列表 `files` 和待补读列表 `pending_files`，两份列表只含文件名及 ID。用户排除的文件和仅由模型推断的候选项不加入续办范围。POST 需传 `confirmed: true` 与 `client_request_id`，同次确认重试复用该标识。原消息被删除或重新生成、文件重名、换版或权限变化时，先返回原工作区核对。新运行也会复查范围，验证失败即停止。可参考[两会话与撤权测试](../backend/tests/test_chat_handoff.py)。

### 查看运行轨迹

在任务中心的「运行记录」打开一次对话运行，选择「运行轨迹」。按事件编号查看规划、累计压缩次数、工具调用、等待与恢复、回答生成、复核和结果。工具成功只表示该次调用成功，写回仍需[核对回执](#查看成果和写回原件)。记录时间可能晚于实际执行，工具耗时以节点注明的毫秒数为准。「已预留补试」表示已占用一次机会，不能据此推断请求已发出或产生费用。用量只列出模型实际报告的 Token 字段。

打开、翻页和刷新都只读取已有记录，不会调用模型或重新执行工具。选择「加载后续节点」继续查看，运行中有更新时可选「查看新事件」。「刷新轨迹」从头读取。这里只显示关键节点，跳号很常见。早期记录已清理时页面会注明范围，无法从轨迹恢复原文。

自动模式有可核验的目标时，展开「目标核验」查看已加载记录中最近一次的检查清单。进度条表示有证据支持的目标占比。清单按顺序显示前 24 项的类别与状态，计数包含全部目标。沿轨迹查看各轮核验数量和重新规划的原因。若还有后续记录，继续加载以查看更新。

「执行阶段」反映当时取得的工具证据。「最终保留证据」只核对实际提供给回答模型的资料。若资料被裁掉或只保留节选，已核验的项目可能退回「未核验」。运行完成时仍可能有缺项，即使全部核验通过也请对照原文检查回答。没有最终核验记录时，不能据执行阶段的进度推定证据完整。旧记录没有清单时只显示原有节点。

[只读接口](../backend/app/api/routes/chat_runs.py) `GET /api/chat/runs/{run_id}/timeline` 要求运行、会话及所属工作区仍归本人所有。[轨迹投影](../backend/app/services/chat_run_timeline.py)借鉴 [DeepSeek Harness 的会话日志投影](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/packages/session/session-projection/README.md)，仅返回固定状态、记录时间、序号与有限计数。首次从 `after=0` 开始，`limit` 默认为 30，可选 1 至 50。后续传回 `next_after`，即使本页没有节点也以该值是否为 `null` 判断是否到达本次查询的末尾。`pruned_through` 标明已清理的最大编号。

### 后台固定计划

1. [显式交接](../backend/app/services/durable_handoff_service.py)校验计划签名和作用域。`durable_task` 只用于后台交接，聊天请求不能直接选它。
2. [后台运行时](../backend/app/services/durable_tool_runtime.py)的 `enqueue` 接收 **1 至 12 步低风险只读调用**，检查依赖、工具快照和 Skill 后台资格，保存计划与一条整次运行的投递记录（Outbox）。
3. Worker 按整个 Run 领取并续租，同时最多执行 4 个就绪步骤。整次期限为 **900 秒**，以入队保存的 `deadline_at` 为准。排队和重试共用该期限。
4. 可重试的基础设施故障最多重新调度 3 次。工具步骤另计尝试次数。等待重试时释放租约，到期再领取。缺失的投递意图由定期核对补齐。
5. 接管时按调用和尝试核对已提交产物，复用有效结果，旧租约不能继续提交。外部请求发出后若尚未留下可复用回执，仍有再次请求的可能。
6. 运行结束后在任务中心查各步状态和产物。关联会话的任务还会更新结果消息。运行检查点清理后，业务产物仍按访问权限提供。
7. 整次状态为 `dead_letter` 或 `failed` 时，用户可显式重放 `dead_letter` 步骤。系统复核工具和 Skill，恢复符合条件的下游，保留其他失败依赖的阻断，并更新原结果消息。

## 判断结果能否使用

| 看哪一层 | 如何判断 |
| --- | --- |
| 执行状态 `status` | 区分已执行、等待、失败和被阻断。排查 `blocked` 先找上游或预算原因。 |
| 质量 `quality_status` | `valid`、`uncertain`、`invalid` 表示通过、存疑、无效。缺少质量信息时不能据此认定有效。 |
| 语义 `result_semantics` | `evidence` 提供证据，`empty_answer` 表示合法空结果，`approval_draft` 表示待确认草案。 |
| 任务完成度 | 对照原始目标和所需交付物逐项检查。例如查无匹配可以回答检索问题，不能证明文件修改完成。 |

[质量规则](../backend/app/services/tools/quality.py)给出继续、重试、回退、重规划、澄清或阻断建议。[完成条件](../backend/app/services/tools/completion_verifier.py)按实际回执和最终提示中的证据核对任务进度。
[聊天运行时](../backend/app/services/chat_tool_runtime.py)对只读回执按完整序列化大小判断，超过 128 KiB 时转存并在检查点保留引用。受保护参数单独加密，公开跟踪只保留脱敏值。
[产物存储](../backend/app/services/agent_artifact_store.py)按用户和项目隔离。重新绑定结果、生成回答或恢复任务时要复核来源权限、工具配置和文件版本。撤权后历史引用可能失效。

## 查看成果和写回原件

在对话或任务详情打开同一次运行。临时分析可按范围回读。私有附件可下载，保存到工作区另有审批。检查交付时，分开核对运行是否结束、附件能否下载、正式文件是否已有对应的可验证版本。

- 读取大结果时，按引用和字符偏移请求下一段。`offset` 从 0 开始，按响应的 `next_offset` 续读。正文只包括允许回读的内容，不能把摘要或单页当作全文。[回读服务](../backend/app/services/artifact_projection.py)只提供工具可展示的正文，页面默认可回读最近 7 天的大结果。无原始技能范围的旧检查点只供原任务恢复。若授权被撤回或来源发生变化，需重新取得资料。
- 另存文件先核对附件的名称与内容。用非空纯文本或 Markdown 附件替换已有 `.txt` 或 `.md` 文件时，选定工作区中的目标，核对原件版本和差异后再确认。[替换前](../backend/app/services/artifact_edit.py)需核对可下载原件与预览正文，字节不一致时先检查编码或上传版本。审批等待期间目标发生变化，应重新预览。拒绝替换会保留原件。
- 若[写入回执](../backend/app/services/artifact_receipts.py)无法与当前版本或下载内容相互核对，先检查项目文件和修订历史。重复批准、重新生成或重新下载都不能替代对原写入结果的核对。

## 接入 MCP、插件和 Skill

MCP 服务提供远程工具或资料。插件负责安装与版本管理。Skill 描述任务步骤、资源及允许使用的工具。先选需要的能力，再决定接入范围。

### MCP 工具与资料

1. 在[工具设置](../backend/app/api/routes/tools.py)添加服务器，选择账号或项目范围，配置凭据并测试连接。带凭据须使用 HTTPS，地址受[网络策略](../backend/app/services/tools/mcp_security.py)限制。
2. 同步工具后检查输入结构、只读性、风险和项目开关。动态工具按[接入规则](../backend/app/services/tools/onboarding.py)提交结果映射、质量约束和测试样例，核对审核摘要。定义变化后重新核验。
3. 验证正常、合法空值、畸形响应和敏感内容。只向模型提供审核范围内的字段或限长摘录。接入内置工具时同步检查[清单](../backend/app/tool_manifests/default_tools.json)和[适配器](../backend/app/services/tools/adapters.py)。
4. [协议客户端](../backend/app/services/tools/mcp_client.py)处理版本协商、旧版握手和流式响应。认证失败、限流或业务超时应分别排查，避免强制降级或重复执行。
5. 只引用资料时，通过[资源服务](../backend/app/services/mcp_resource_service.py)列举并选择 URI，由远端读取。配置或授权变化后重新选择，避免把 URI 当作本机路径。

### 插件与 Skill 发行

在 Auto 中同时点名多个已启用的 Skill 时，若没有单独激活某个 Skill，模型可通过[上下文读取](../backend/app/services/agent_graph/context_reads.py)分别选择名称明确的方法供回答参考。规划器只看到原问题中匹配的名称和新增数量。说明正文留在回答阶段，不能激活工具、脚本或写入权限。输出合同不一致时保留先选的方法。停用、版本变化或项目授权撤回后不能继续使用旧说明。

- 在 `/plugins` 查看[预检和安装接口](../backend/app/api/routes/plugins.py)，确认发行版本、权限和依赖，安装后检查目标项目开关。升级或回滚后重新测试原任务。
- [市场](../backend/app/services/plugin_market.py)区分账号私有内容和公开发行。私有说明型 Skill 不自带工具权限。本人在原收件箱批准的[历史说明](../backend/app/services/skill_guides.py)在原范围内作为说明型 Skill 使用，撤回仍在原收件箱操作。公开发行由独立审核员批准或驳回，作者可撤回。
- 导入[资源包](../backend/app/services/skill_bundle.py)时检查路径和可执行脚本。[GitHub 导入](../backend/app/services/skill_github.py)固定提交和文件摘要。审核时核对实际资源及脚本内容。
- [Skill 目录](../backend/app/services/skill_catalog.py)在运行时解析当前发行和允许列表。显式选择优先。自动模式只匹配当前可用且名称、标识或示例明确命中的唯一技能。匹配有歧义时请直接选择。自动匹配不会开启联网、写入权限或脚本授权。排查「能安装但不能执行」时，分别核对发行状态、项目授权、所需工具和凭据。

## 沙箱执行、交付与版本恢复

[沙箱服务](../backend/app/services/sandbox_service.py)处理预览和授权。环境隔离、镜像、配额配置与运维步骤见[运行手册](../deploy/SANDBOX.md)。

1. `sandbox.execute` 支持 `code`、`command`、`script`。预览时核对输入文件、执行内容、Skill 发行和资源范围。浏览器及 stdio MCP 需各自审批。
2. 一次性任务适合单次交付。多步处理可选任务会话，授权绑定用户、项目、关联任务、输入版本、镜像、配额及 Skill 发行，范围内可复用工作副本。原件、镜像或策略变化时重新预览授权。
3. `sandbox.files.*` 操作会话副本。若确认提交删除项，对应正式文件也会被删除，不能依赖该文件的版本面板找回。命令尚未完成时先等待或取消，结束后可撤销会话授权。
4. Worker 接管运行中的作业需要远端沙箱 ID 和命令 ID 才能继续收集。缺少任一标识时派发状态未知，应核对已有产物并重新预览授权。
5. 只需交付时下载产物。要另存到工作区，单独确认保存。要修改正式原件，使用 `sandbox.workspace.preview_commit` 核对新增、修改和删除项，再确认提交。
6. [工作副本服务](../backend/app/services/sandbox_workspace.py)按路径、大小和摘要比较文件，提交时复核差异版本、正式原件、权限和格式。出现冲突先保留所需输出，再基于最新原件重做差异。
7. 覆盖时记录 `FileRevision`。在版本面板选目标版本，发起[恢复提案](../backend/app/api/routes/agent_runtime.py)并完成一次性确认。系统复核当前与目标版本，沿用文件 ID 并新增版本。
8. 二进制恢复需要保留的原件。只有摘要且原件已回收的版本无法还原。恢复后复读正文或下载核对，知识库文档版本另行管理。

## 验证与排错

先记录工作区、Run ID、调用 ID、审批或作业 ID、时间和脱敏错误码。不要把原始参数、密钥和文件正文贴进日志或工单。

| 现象 | 优先核对 | 回归用例 |
| --- | --- | --- |
| 工具提前结束或重复查询 | 先看诊断中的结束原因，再对照 `tool_agent_progress` 的新增证据数、连续无进展轮数和预算 | [续轮判断](../backend/tests/test_tool_loop_progress.py)、[自动模式](../backend/tests/test_auto_agent.py) |
| 工具未出现 | 区分未召回、无权限、Skill 限制和语义回退 | [候选](../backend/tests/test_tool_selector.py) |
| MCP 能连接却无可用结果 | 对照协议响应、映射样例和审核摘要 | [协议](../backend/tests/test_mcp_protocol_compatibility.py)、[接入](../backend/tests/test_tool_onboarding.py) |
| 已确认仍在等待 | 检查同轮其他引用、作业终态、聊天截止时间与 Worker 心跳 | [聊天恢复](../backend/tests/test_chat_tool_recovery.py) |
| 后台卡住或重复执行 | 查 Outbox、租约版本、下次领取时间和产物提交点 | [后台运行](../backend/tests/test_durable_tool_runtime.py)、[数据库接管](../backend/tests/test_durable_graph_postgres.py) |
| 下载成功但原件未变 | 核对是否只下载、是否提交、版本是否冲突 | [文件审批](../backend/tests/test_workspace_file_tools.py)、[沙箱会话](../backend/tests/test_sandbox_sessions.py) |

在仓库根目录使用后端环境运行 `PYTHONPATH=backend python -m unittest backend.tests.test_tool_run_policy backend.tests.test_durable_tool_runtime`。
数据库接管测试需将 `TEST_POSTGRES_URL` 指向隔离测试库。检查跳过项，确认覆盖提交前后中断、旧租约迟到和撤权后恢复。

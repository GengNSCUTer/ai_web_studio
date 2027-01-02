# 长期记忆维护指南

排查时分开看两条路径。回答前按需读取已生效记忆，回答成功后由后台扫描用户原话、生成候选并审核。
[聊天历史和滚动摘要](chat.md)也能让模型看到以前说过的话。仅凭回答提到旧信息，无法判断长期记忆是否生效。

## 哪些问题会读记忆

Auto 只在本轮已允许相关记忆检索时，才可从原问题选取子问题进行[本地补查](../backend/app/services/memory_retrieval_service.py)。补查沿用原有条数、字符和项目范围，只补充事实，不发送记忆到工具规划模型或额外的向量接口。停读、仅应用行为偏好、关闭记忆时不会补查。停用或修改的记忆会在生成前再次核对。

[读取策略](../backend/app/services/memory_injection_policy.py)先看开关和本轮原始问题，[检索服务](../backend/app/services/memory_retrieval_service.py)再决定查哪些记录。

| 本轮输入或状态 | 预期行为 |
| --- | --- |
| 总开关关闭、空输入、纯寒暄、明确说「本轮不用记忆」 | 跳过记忆检索，查看 `disabled` 或 `skipped` 及原因 |
| 「Redis 是什么？」 | `behavior_only` 只查适用的回答偏好，跳过事实检索、选择缓存和向量调用 |
| 「我们项目的 Redis 缓存多久过期？」 | `relevant` 按当前用户和项目执行词法与向量混合召回 |
| 「你记得我的回答偏好吗？」 | `explicit_recall` 走显式回忆路径，仍受权限和有效性检查 |
| 「展开说说」 | 复核紧邻上一轮实际注入的互补事实，按本轮预算整条保留 |
| 「继续说说 Kafka 消费者设置」 | 出现新主题，按新问题检索 |

语言偏好按本轮明确要求、项目偏好、个人偏好的顺序处理。代码任务还会检查详细中文注释偏好。
[记忆仓库](../backend/app/repositories/memory_repo.py)限制用户和项目范围，过滤停用、过期及来源不可用的记录。
[选择缓存](../backend/app/services/memory_read_cache.py)保存末次重排使用的有效候选 ID、正文摘要和分数，混合与词法两路合计最多 16 条。这样再次提问时可在同一组候选上计算词频和关联。命中后仍从数据库核对版本、范围与来源。向量不可用时检查 `mode` 和 `fallback_reason`。

[纯续问逻辑](../backend/app/services/memory_working_set.py)核对同一用户、项目、会话、连续消息序号、成功状态和生成版本。
只从上一轮 `ChatRun.context_json` 的 `injected` 取直接命中的事实和项目记录，按上轮问题复核词法相关性。仅有语义或关联证据、上轮失败、拒存或停读都不沿用。连续纯续问只传一轮，记录标为 `working_set`，不再作为下一次的来源。

每条候选都要保持原版本和原范围。按本轮权限复核来源、有效期与敏感标记，再与同项记录比较项目范围、临时值和更新时间。新覆盖只能淘汰旧值，不会借续问自动注入新值。需要读取新值时，请重新点明主题。语言等偏好按本轮重选。事实与偏好共用下述数量和字符预算，扩展名额只给有直接词法和强语义证据的事实。整个过程不新增向量请求。

普通问答的事实与偏好合计默认最多 3 条，纯词法降级保留这个上限。混合检索先核验范围、有效期、来源和冲突，再对[候选事实](../backend/app/services/memory_coverage.py)排序。相同项目、类型、会话、创建日和来源消息中，空白归一后相同的正文仅保留高分项，短于 12 字符时还核对标题，避免合并含义不同的短值。数值或日期不同的更新仍按原有同项覆盖规则处理。排序兼顾余弦相似度、词法覆盖、尚未覆盖的低频查询词和共同线索，按候选词项被已选记录覆盖的比例降低重复度高的摘录权重，保留提供新细节的事实。来源相同只降权一次。有会话标识时区分同一天的不同会话，缺少标识时才按创建日分组。创建日只影响排序和去重，不代表事实发生时间。

最多取 3 条词法命中且余弦相似度至少 0.55 的事实作依据。一跳补充要求与最强依据的余弦差不超过 0.20。相似度至少为 0.45 时，可按共同低频词、多条依据共同支持或词形匹配补充。低于 0.45 且没有词法命中的事实，只有语义排名在前 5、与同一条依据共享至少 3 个查询以外的低频词才可补充。低频线索在两种情形下获得相同的支持加分，仍受正文重复与来源重复惩罚。仅靠这种关联入选的记录标记为 `linked`，不能继续扩展或用于下一次纯续问。只在已有候选中计算，偏好和行为记忆不作关联依据。

至少 4 条不同事实符合以下任一条件时，合计上限按符合条件的数量提高到 4 或 5 条。额外名额仅供这些事实使用。所有记录共享 `memory_max_chars`，放不下的记忆整行舍弃。

- 词法命中、相似度不低于 0.55 且与入选记录最高相似度相差不超过 0.10。
- 通过上述一跳关联检查。

设计参考 [Mem0 的多信号评分](https://github.com/mem0ai/mem0/blob/01e7109/mem0/utils/scoring.py)（Apache-2.0）和 [Hermes 的跨会话检索](https://github.com/NousResearch/hermes-agent/blob/0d0a503/tools/session_search_tool.py)（MIT），本地实现覆盖排序。区别于 [DeepSeek Harness 的可选 MCP 记忆服务](https://github.com/deepseek-ai/deepseek-harness/blob/c66d0951286d8351e85186dc50d660ae2703ba4c/docs/user/guide/mcp-memory.md)，此处不新增外部记忆调用。

[上下文组装](../backend/app/services/chat_context_assembly_service.py)在构建提示前复核记忆。即将发送回答或审核请求时，再检查实际注入记录的有效性。若审批等待期间关闭记忆、纠错、遗忘或切换项目，旧内容不得继续进入新的模型请求。
最终按预算裁剪后保留的完整行统计 `injected_count`，其中包含偏好。

## 拒绝保存、停读和关闭

| 用户意图 | 处理边界 |
| --- | --- |
| 「我喜欢简短答复，但这条不要保存」 | 整条原消息排除在提取之外，不写选择缓存，也不用来扩展后续检索词 |
| 「本轮不要使用长期记忆」 | 控制本轮读取，包括 Auto 本地补查。「这次不要使用之前的记忆」同样生效，下一轮指代续问不会把这段原话加入记忆检索词。若也不希望保存，应明确拒存 |
| 关闭自动候选 | 停止普通自动提取。总开关开启时仍可明确要求记住或忘记，显式记住留待审核 |
| 关闭长期记忆 | 停止读取和新触发分析，保留已有记忆、任务与观测记录 |
| 不再使用已有记录 | 在设置页定位目标并撤销，或发出明确的忘记请求并核对处理结果 |

[拒存判断](../backend/app/services/memory_extraction_policy.py)先于分片。自动提取、手动建议、重提取和旧任务恢复都要过滤拒存来源。只有来自普通聊天的用户消息才有资格进入提取流程。导入的旧问答、计划自动发送的目标、工具回执及代理输出都不能充当本人新输入。
同批其他合规消息仍可处理。拒存不删除聊天记录，不阻止本轮相关性查询，也不会抹去历史或摘要。
常见中英文明确表达可被识别，复杂引文和含糊口语仍可能误判。

需要按原话查找本人发过的问题，可主动使用[工作区问题查找](chat.md#找回已发问题并创建计划)，无需开启长期记忆。选择自动模式并[允许本轮查历史问题](chat.md#允许本轮查历史问题)会把采用的摘录发送给本次回答模型。该选择不改变长期记忆设置，也不授权保存摘录或调用工具。明确要求不查历史或记忆时，补查会跳过。

关闭总开关后，扫描只维护完成位置，推进 `memory_scan_cursor` 并清空缓冲，跳过正文分类和新增触发观测。
重新开启不会补扫关闭期间的输入。外部模型已经收到的请求无法撤回，后台提交前会再次检查授权。

## 候选如何产生和审核

[设置服务](../backend/app/services/setting_service.py)新建账户设置时默认开启长期记忆和自动候选，关闭自动生效及低频语义判断。
[数据库模型](../backend/app/models/user_setting.py)的自动候选列默认值为关闭，排查已有账户要查看实际设置。
`memory_max_chars` 默认 4000，设置服务限制在 500 至 20000。要停用记忆请使用 `memory_enabled`。

1. [Run 成功事务](../backend/app/services/chat_run_service.py)登记待扫描轮次。[候选运行逻辑](../backend/app/services/memory_candidate_runtime.py)按会话顺序消费，复核项目、生成版本和开关。
2. [触发策略](../backend/app/services/memory_trigger_policy.py)区分跳过、缓冲、立即抽取和控制请求。纯问题通常跳过，未决表述进入持久缓冲。
3. 普通缓冲按 `memory_auto_candidate_turn_interval` 成批处理，默认 4。明确长期偏好、正式决定或更正可提前触发。
4. 开启 `memory_semantic_trigger_enabled` 后，[低频复核](../backend/app/services/memory_semantic_gate.py)可辅助判断缓冲内容。触发只决定是否排队。
5. 提取前先对整条消息脱敏，再按句子和空白分片。候选需能回到用户原话核对，外部引文和助手回答不能当作用户事实。
6. [冲突检查](../backend/app/services/memory_conflict_service.py)结合事实键和语义判断。遇到冲突先查看旧值、来源与范围，再决定保留或替换。
7. `memory_auto_activate_enabled` 只允许符合授权、来源、时效、风险和冲突条件的候选自动生效。其余待审项须人工确认。

例如「我的项目使用 PostgreSQL，问题是如何优化索引？」含独立陈述，可以立即排队。
带问句的混合来源仍需人工审核。检查候选是否仅保留项目事实，避免把待解决的问题固化成偏好。

## 来源失效与版本历史

[来源校验](../backend/app/services/memory_source_service.py)比对提取快照、原消息、用户、来源会话和项目。
改写或删除原话、移动来源会话、旧提取记录缺少快照，都可能导致「来源已失效」。人工确认过的提取项也受此约束。
失效记录可供本人核对，但不进入回答。无提取来源的手工记忆按自身作用域处理。

下文的[管理接口](../backend/app/api/routes/memories.py)省略后端前缀 `/api`。单项操作相对 `/memories/{memory_id}`，下列写操作使用 POST。

- `check-conflicts` 复核冲突，`approve` 确认候选，`reject` 拒绝候选，`revoke` 撤销已生效记录。
- `reextract` 用于重新提取。确认失效内容仍正确时，可对 `active` 或 `pending` 项使用 `save-independent`。
- [另存逻辑](../backend/app/services/memory_service.py)校验 `expected_version` 和项目权限，新建独立手工记录，旧项标为 `superseded`。
- 替换时核对 `expected_target_version`。版本变化后重新加载并复审，避免覆盖并发修改。
- `GET /memories/{memory_id}/history` 沿替换关系查看版本。`truncated` 为真时只返回部分历史。
- [项目整理](../backend/app/services/memory_maintenance_service.py)生成提案，处理前核对项目、关联条目与原文证据。

## 排查与验证

**没有候选**　依次查看 `GET /memories/trigger-decisions`、`GET /memories/extraction-jobs` 和 `GET /memories/activity/{conversation_id}`。
先确认成功轮次已扫描，再区分跳过、等待批次、已排队、来源变化和待审核。总开关关闭期间没有新增决策是预期行为。

**概念题带出项目事实**　在新会话问「Redis 是什么？」，检查 `memory_retrieval` 中的 `read_decision`、`read_reason` 和 `embedding_calls`。
预期只读偏好，记忆向量调用为零。若 `injected_count` 非零，先查 `behavior_key`，再排查历史、附件和知识库来源。

**撤销后续问仍提旧值**　先问项目配置，确认事实实际注入，再撤销该项并问「展开说说」。
检查 `working_set_hit` 和注入记录 ID。旧值可能仍在对话原文中，可用新会话复查。

在已安装依赖的 `backend/` 下运行以下回归。真实数据库范围与索引另见 [PostgreSQL 集成用例](../backend/tests/test_memory_postgres_integration.py)。

```bash
PYTHONPATH=.. python -m unittest -q tests/test_memory_retrieval.py tests/test_memory_working_set.py tests/test_memory_trigger_runtime.py tests/test_memory_conflicts.py tests/test_memory_correctness.py
```

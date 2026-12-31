# 知识库维护指南

排查一条回答时，先记下用户、库、文档、Job、活动索引版本、检索日志和消息生成 ID。
沿着「原文 → 解析预览 → 活动 Chunk → 候选 → 最终证据 → 回答标签」找出事实首次消失的位置。
索引 Generation 标识整库快照，消息 generation_id 标识一次回答，两者独立。

## 从文档到可检索快照

以下[路由](../backend/app/api/routes/knowledge.py)以 `/api/knowledge-bases/{knowledge_base_id}` 为起点。读写都要核对当前用户的库归属。

1. 上传后在 `documents` 核对文件。对 `documents/{document_id}/parse` 发 POST，去 `jobs` 查解析进度。
2. 解析完成后读 `documents/{document_id}/markdown-preview`，核对目标段落、章节、表格和图片。缺字先查[解析器](../backend/app/services/knowledge_parser_service.py)。
3. 此时 `parse_status=parsed`、`index_status=pending`。对同一文档的 `index` 发 POST，等索引作业完成。
4. 用 `retrieval-test` 验证一个原文特有短语，再用 `retrieval-logs` 对照真实问答。仅凭上传成功无法判定可检索。

[入队服务](../backend/app/services/knowledge_service.py)检查待处理配额，同一事务保存文档状态、Job 和所需 Outbox 事件。
[Worker](../backend/app/services/knowledge_job_runtime.py)把事件发布到 Redis Stream，消费者凭数据库租约执行解析或索引。
Markdown 与 MinerU 图片路径区分 Job 和租约版本。只有有效持有者可以更新产物指针，迟到的旧结果不能覆盖新结果。

[索引构建](../backend/app/services/knowledge_index_service.py)从领取时的基线复制其他文档块，为当前文档切块、计算向量，校验数量与维度。
新版本先写 Chunk，再用持久化的块构建 BM25 和清单。向量在 PostgreSQL，词法文件根目录由 `KNOWLEDGE_INDEX_DIR` 指定。
只有有效租约能把快照置为 `ready` 并尝试激活。用比较并交换（CAS）核对基线，成功后切换 [active_index_generation](../backend/app/models/knowledge.py)。
若另一作业先切换，同一事务把竞争失败的快照置为 `superseded`、释放租约并安排重试，提交后才确认消息。
重试从新基线重建，防止同库并行导入时丢掉先完成的文档。读请求只跟随活动指针，旧库兼容 `legacy`。

## 切块与溯源

- 普通模式直接使用块正文。Parent-Child 模式用 Child 做向量化、召回和排名，展开父文发生在排序之后。
- 同一用户、库、文档和版本内，每个父块仅首个 Child 保存 `parent_content`，其他块以 `parent_chunk_index` 指向锚点。
- [仓储](../backend/app/repositories/knowledge_repo.py)按上述范围批量取锚点。缺父文时回退 Child，不能跨版本读取最新解析文件来补旧证据。
- 章节路径和幻灯片号按 Child 在规范化 Markdown 中的起点确定。核对 `source_start`、`source_end` 时要用同版正文。
- [父块组装](../backend/app/services/knowledge_parent_context.py)按父块归并，最高排名 Child 代表该组，父块身份不明的块保留独立。
- 长父文按剩余证据分配字符预算，围绕命中偏移最多取三段。取窗后复核原文，必要时回退完整 Child。
- 旧的重复父文可直接读。[压缩脚本](../backend/scripts/compact_parent_metadata.py)传 `--user-email` 默认预览，`--apply` 会锁定并改写元数据，冲突组跳过。

## 召回、过滤和排序

[问题改写](../backend/app/services/knowledge_query_rewriter.py)尝试消解追问，指代不明或配置缺失时保留原问题。改写和[双语扩展](../backend/app/services/knowledge_query_expansion.py)共用[结构化补全](../backend/app/services/structured_output.py)，单次调用分别限时 8 秒和 4 秒。超时、重复键、未知字段或类型错误都会保留该步骤的输入问题。
复现时同时保存原问、检索问和 `knowledge_query_rewrite`，避免拿孤立短句与有历史的 Chat 直接比较。

[双语检索开关](../backend/.env.example) `KNOWLEDGE_QUERY_EXPANSION_ENABLED` 默认关闭。设为 `true` 后，含汉字且不超过 500 字的待检索问题会发给账户配置的 OpenAI 兼容或 vLLM 聊天模型，在原问题后追加英文译文。待检索问题可能包含从上文消解出的敏感信息，调用可能计费。启用前请确认服务商可接收这些内容。服务不支持、地址无效或翻译请求超时等普通故障会回退到原问题。运行额度耗尽、授权撤销或租约失效时会中止本轮检索，并取消仍在进行的同批任务。

设置或关闭后，重启执行检索的 API 和 `agent-worker` 进程，单独运行的评测也要核对环境。设回 `false` 可关闭自动扩展，代码显式指定的检索策略优先。同一次运行的多库并发只请求一次翻译，成功结果通过 [cachetools](https://pypi.org/project/cachetools/8.0.5/) 在进程内按用户、模型、服务地址与凭据隔离，最多 256 条，30 分钟后失效。命中时不再请求翻译，各库仍分别核对权限和检索资料。

| 环节 | 应核对的约束 |
| --- | --- |
| [过滤参数](../backend/app/schemas/knowledge.py) | 文档、文件类型、页码上下界、章节先缩小范围，再取各通道 TopK。向量 SQL 和词法允许集必须同用户、同库、同版本。 |
| 章节 | `section_query` 检查 `section_path`、`section_title`、`heading`。幻灯片编号与页码分开处理。 |
| [向量](../backend/app/services/knowledge_vector_search.py) | `score_threshold` 作用于原始余弦，设为 0 关闭用户下限。查模型、维度及活动块向量是否齐全。 |
| 词法 | BM25 提供原始分及 IDF 加权覆盖特征。仅词法命中时向量分可为空。 |
| [混合检索](../backend/app/services/knowledge_retrieval_pipeline.py) | 并发运行两路，用 RRF 融合名次。单路异常查 `hybrid_fallback_reason`，区分故障与正常零命中。 |
| 精排 | 超时、空响应或无效结果可退回原排序，查 `rerank_fallback_reason`。不能把精排或融合分当作余弦阈值。 |

[额外门槛表](../backend/app/services/knowledge_relevance.py)目前为空。`KNOWLEDGE_EVIDENCE_COVERAGE_ENABLED` 默认关闭，独立于父块取窗。
变更前比较留出集的正例召回、负例误入和多证据全覆盖，参见[评测指南](evaluation.md)。跨库统一精排与最终回答的分项结果见 [SQuAD 公开四库检索与回答](evaluation.md#squad-公开四库检索与回答)。
[读线程](../backend/app/services/knowledge_read_runtime.py)每进程两个，各自使用短 Session，PostgreSQL 单条语句限时 3 秒。
[配置](../backend/app/core/config.py)中 Chat 检索默认限时 25 秒。超时先区分连接等待、SQL、词法冷读、模型请求和跨库精排。
多库检索时，某库的归属或活动片段计数查询超时只跳过该库。界面提示资料可能不完整，诊断里 `knowledge_retrieval_error=1`，其他库仍可返回证据。预算、授权、租约失效或取消会终止本轮检索。
[词法缓存](../backend/app/services/knowledge_lexical_cache.py)按文件身份区分版本及原子替换，同文件冷读去重，LRU 上限 8 项、估算 64 MiB。

## 从检索结果到引用

在 Auto 中选好知识库，可以要求「仅用知识库，对两个对象分别核验」。[按需补查](../backend/app/services/chat_context_readers.py)只能在本轮选择的库内使用原问题中的连续片段，按工具调用、规划和时间预算计费。显式禁止工具、联网或再次检索时不发起补查。仅知识库任务关闭其他工具，规划器可在复核后查看最多 6 条候选的有限摘录。混合工具任务只提供库序号、引用编号和原问题词的覆盖情况。补查合并重复片段，最终引用仍按回答预算和当前文档版本核验。接管时需要重新检索，旧的候选计数不能恢复正文。

开启自主协作并选中知识库后，只有主任务可以补查，调用计入团队共享预算。成员只接收各自的工作区文件任务，不能读取知识库、记忆或 Skill 说明。只要求使用知识库时，主任务不派发成员，也不提供文件工具。含知识库的任务不能进入文件续办。

[上下文服务](../backend/app/services/knowledge_context_service.py)在单库 Chat 中保留扩展候选，父块去重后继续补足数量。检索测试保留 Child 排名。

多库检索时，各库独立核对归属和活动索引。首个通过检查且有索引片段的库加载用户配置，成功后仅供该用户本次检索共用。加载失败时其他库可重试。统一精排前会重新读取配置。

同一次检索中，用户、服务商、端点、凭据、模型、维度和实际送入模型的文本均相同时，[检索管线](../backend/app/services/knowledge_retrieval_pipeline.py)只发一次查询向量请求。单库超时不会取消其他库正在等待的向量，整轮结束时回收任务，下一轮重新请求。
多库按局部名次交错取最多 100 个候选。各参与库均开启精排且还有时间时尝试统一精排，失败或关闭时沿用交错顺序。查诊断中的 `knowledge_global_ranking`，`global_rerank` 表示统一精排已采用有效结果，`local_rank_interleave` 表示沿用交错顺序。要核对实际请求次数和重排前后名次，参见[硅基流动三库对照](evaluation.md#硅基流动三库对照)。
合并后统一分配 KB 编号并关联各库日志。`candidates_json` 保存候选，`selected_json` 保存 RAG 阶段选择。

1. [证据单元](../backend/app/services/evidence_context.py)携带服务端分配的 KB 或 T 标签、正文及出处。资料里的伪标签无法注册来源。
2. 全局预算按单元保留、节选或移除。标题不能单独充当证据，避免截断代码、链接和完整 JSON。删除单元后不挪用其编号。
3. 同一批保留单元生成 Prompt 和 `context_details.final_source_map`。对照消息 `external_sources`、日志 `sources_json` 与卡片正文。
4. `matched_child_ids` 记录命中。判断哪些内容实际进入模型时看 `retained_child_ids`、`retained_ranges`、`citation_body_truncated` 及最终正文。
5. [审计器](../backend/app/services/citation_audit_service.py)在终态解析整份回答的 `[KB1]`、`[T1]` 等标签，忽略转义和代码示例，去重后核对本轮映射。
6. 只要最终提示含知识证据，生成前、每次模型审核前及[正式提交事务](../backend/app/services/chat_run_service.py)内都会[复核](../backend/app/services/knowledge_read_runtime.py)用户归属、文档版本、活动代次和原始片段。节选按裁剪前的片段核对，父块还检查实际使用的锚点及保留的 Child。旧索引缺少文档版本时，召回查询同时读取所属文档的版本。
7. 来源、正文与审计随终态一起发布。若出现 `knowledge_scope_changed`，先检查文档是否重建、片段是否删除或归属是否变化，再重新提问。核验失败或运行取消时，草稿和该批来源不会进入聊天快照或 SSE。断流后从历史核对 `citation_audit`，旧消息空值表示没有审计记录。

当最终上下文仍有知识库片段时，[知识库片段引导语](../backend/app/services/knowledge_context_service.py)与[原文短答评测](../backend/app/services/knowledge_e2e_evaluation_service.py)都要求按对象、关系和时间核对证据。聊天在事实旁标注 `[KBn]`，仅在要求原文短答时提取最短完整片段。[公开短答评测](../backend/scripts/public_rag_answer.py)先选直接支持答案的段落，将标签单列在 `citations`，再将足以作答的最短连续原文写入 `answer`，无依据时返回空答案和空列表。普通评测仍要求逐项标注，以便核对每条结论。

排查[公开短答](../backend/scripts/public_rag_answer.py)失分时，先看 `gold_cited` 是否引用标注段，再看 `verbatim_in_cited` 是否能在实际引用的任一段中找到非空答案原文。两项都无法单独证明答案正确。汇总 `answer_matches` 按原评分规则归一化后，区分完全匹配（`exact`）、连续包含完整参考答案但多出词（`extra_context`）、部分词重合（`partial_overlap`）、无词重合（`no_overlap`）和空答（`empty`）。仅记录类别、标志和计数，不保存模型回答原文。

引用审计的 `passed` 只确认标签范围。纯知识库快捷聊天在完整、版本明确、无检索缺口且未开启严格回答等条件均满足时可只查标签，此时 `answer_review_status=citation_only` 且 `support_checked=false`。裁剪、旧格式缺版本、父子块、混合来源和 Auto 仍需模型审核。`needs_review` 可以与回答 `done` 同时出现，保留原文复查。
`unknown_citation` 表示编号未注册，`source_not_in_final_prompt` 表示已注册但被排除。缺标签查 `missing_citation`，全被裁掉查 `no_injected_evidence`。
无需引用时可为 `not_applicable`，取消或失败为 `incomplete`。核对结论是否被原文支持，另用[逐断言评审](../backend/app/services/knowledge_claim_review.py)。

## 恢复和故障定位

| 症状 | 按顺序排查 |
| --- | --- |
| 文档长期 queued | 对照 Job、`available_at`、Outbox 状态、Worker 心跳、Stream 和消费组。没有 Outbox 的孤立记录不在自动补偿范围。 |
| 已发布但未执行 | Worker 启动及每 30 秒扫描最多 50 项。已发布满 120 秒且到期仍待执行的任务复用最近事件 ID 重投。消费组丢失可重建。 |
| running 停滞 | 查 `lease_owner`、`lease_version`、`heartbeat_at` 和过期时间。默认租期 90 秒，过期后按尝试次数退避，默认最多 3 次。 |
| dead_letter | 查 `error_code` 和文档错误，修复解析输入、凭据或模型配置后从对应文档入口重提。不要手改活动指针或伪造成功状态。 |
| 新文档搜不到 | 查基线竞争、活动版本、词法清单和过滤条件。用同一问分别跑 lexical、vector、hybrid，再打开精排定位损失。 |
| 有命中却无引用 | 依次核对去重代表、保留范围、全局预算、最终映射和审计原因。原文定位能打开的内容可能长于模型看到的节选。 |

按 Generation 对齐构建日志的复制量、新增块、Embedding 次数及耗时、数据库写入与 BM25 字节数。按 `knowledge_job_recovery` 查失效租约。
从仓库根运行 `PYTHONPATH=backend backend/.venv/bin/python backend/scripts/report_knowledge_generations.py`，只读盘点超过 24 小时且无活动指针或有效构建租约保护的版本。
[盘点结果](../backend/scripts/report_knowledge_generations.py)只供容量分析。恢复备份时一起核对数据库、私有上传和索引目录，抽查原文、双路召回和历史引用。

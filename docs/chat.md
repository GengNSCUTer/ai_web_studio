# Chat 运行与上下文维护指南

排查一轮回答，先记录会话 ID、Run ID、助手消息 ID 和 `generation_id`。
同一条助手消息可以重新生成。用 Run 定位一次执行，用生成版本判断结果能否写回。
下文接口路径省略后端统一前缀 `/api`。

## 创建与重试

[路由](../backend/app/api/routes/chat_runs.py)接收请求，[Run 服务](../backend/app/services/chat_run_service.py)负责幂等、配额和状态转换。

| 操作 | 请求 | 返回或检查点 |
| --- | --- | --- |
| 发送新问题 | `POST /chat/runs` | 202 和 Run 快照，保存返回的 ID |
| 重新生成 | `POST /chat/runs/regenerate` | 校验当前轮次，重置助手消息并更新生成版本 |
| 编辑末轮问题 | `POST /chat/runs/edit` | 修改末轮用户消息，启动新 Run |
| 刷新或恢复 | `GET /chat/runs/{run_id}` | 读取本人任务状态、正文和 `last_event_id` |

每次用户操作生成一个 `client_request_id`。提交超时后用同一标识、同一载荷重试。
同一用户重复提交会取回原 Run。复用标识但更换操作或载荷会返回 409。
[消息初始化](../backend/app/services/chat_turn_bootstrapper.py)、Run 和初始事件在创建事务内提交。202 只表示已受理。

## SSE、停止与恢复

1. 用 `GET /chat/runs/{run_id}/events?after=N` 订阅，首次从 0 开始，已应用快照则从其尾号开始。
2. 按序应用增量，处理成功后再推进游标。断线后订阅原 Run，避免重复发送问题。
3. `Last-Event-ID` 格式为 `run_id:序号`，与 `after` 同传时取较大值。跨 Run 或超过尾号会返回 400。
4. 事件已裁剪时，收到 `run_snapshot` 要用快照替换本地正文，再从其尾号续读。终态尾游标也可能收到快照。
5. 根据快照或终态事件结束等待。连接关闭本身不能证明任务成功或已取消。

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
- `finish()` 同步正式正文与终态事件，失败或停止时可保留部分正文。成功轮次同时登记[记忆扫描](memory.md)。
- 扫描由后台按会话顺序消费，扫描结果和待处理记录的移除一起提交。模型抽取另有任务，聊天成功不代表记忆启用。

[消息仓库](../backend/app/repositories/message_repo.py)统一历史、摘要和记忆的顺序。未编号旧消息按时间和 ID 排在已编号消息前。
新序号在会话锁内取持久水位、现存最大值与两个记忆游标的最大值再递增。删除末尾消息也不能复用旧号。
SSE 事件序号只在单个 Run 内有效，不能用于定位会话历史。

## 历史覆盖与摘要恢复

[组装入口](../backend/app/services/chat_context_assembly_service.py)在读取记忆、知识和工具资料前执行[历史预检](../backend/app/services/chat_summary_coverage.py)。
完整历史模式要求有效摘要与其后的原文连续覆盖到当前问题。生成前再次校验会话修订、生成版本和原文。

- 预算够时保留摘要边界后的全部原文。模式中的消息数只用于预算紧张时选压缩目标。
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

[预算规划器](../backend/app/services/context_governance_service.py)按 `context_mode` 分配扣除输出后的空间。

| 模式 | 输入目标比例 | 附件占输入比例 | 摘要占输入比例 | 压缩时近期消息目标 |
| --- | ---: | ---: | ---: | ---: |
| `conservative` | 85% | 20% | 10% | 10 |
| `balanced` | 95% | 28% | 12% | 16 |
| `long-context` | 98% | 34% | 14% | 24 |

输入目标有 4096 Token 下限，但不会超过剩余窗口。字符上限取 4000 与输入 Token 预算乘 8 的较大值。
`SUMMARY_SOURCE_TOKEN_TARGET` 默认 8192，只控制单批来源目标。提高它无法扩大模型窗口。
[附件选段](../backend/app/services/attachment_context_service.py)受字符和 Token 双限制，图片按张估算。上传预览长度不能证明模型读到了全文。
显式选择的资料优先保留。完整覆盖模式保护摘要和未压缩历史，先裁普通资料，再裁优先资料，最终复算实际请求。
必要输入仍超限会报 `context_budget_exceeded`，保留完整问题。减少附件或缩短问题后再试。

## 验证与排查

- 回答遗漏早期约束时，核对 `history_coverage`、`summary_repair_status`、`summary_remaining_backlog`，再查看摘要来源和原文。
- 资料未被采用时，核对 `model_context_window_source`、`budget_reserved_output_tokens`、`prompt_preferred_reference_layers` 和各层实际保留量。检索命中只证明找到候选。
- 回答中断时区分模型输出上限 `output_token_limit`、审核额度 `answer_review_budget_exhausted` 和存储额度 `output_budget_exhausted`。
- 在测试会话中断开 SSE，再按旧游标恢复。检查正文无重复、停止后刷新仍为同一终态，并比对 Run 与正式消息。

在已安装依赖的 `backend/` 下执行以下回归。未配置隔离测试库 `TEST_POSTGRES_URL` 时，摘要生命周期集成测试会跳过。数据库并发与通知另见 [PostgreSQL 用例](../backend/tests/test_chat_runs_postgres.py)。

```bash
python -m unittest -q tests/test_chat_runs.py tests/test_context_budget_boundaries.py tests/test_context_summary_lifecycle.py tests/test_summary_output.py
```

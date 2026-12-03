# 单机部署与运行检查

最新代码迁移头为 `20261203_02`，工作副本正文移至私有文件存储，并增加正式文件版本审计与回收。升级步骤见 [OpenSandbox 运行手册](SANDBOX.md#任务级会话升级)。

当前迁移头为 `20261202_01`，引入 OpenSandbox 执行回执。沙箱切换见 [沙箱部署手册](SANDBOX.md)。`20261130_05` 引入 LangGraph 持久化结果生命周期。先停止新请求，让旧 Worker 排空已领取的聊天与后台 Run，并处理等待审批。备份数据库与私有上传目录。迁移保留历史结果 ID 后删除 `agent_steps` 和 `agent_artifacts`，回退需恢复升级前备份。新版 Agent Worker 负责回收私有聊天导出。可先盘点升级前的孤儿文件，命令见 [261 LangGraph 原生工具状态与结果存储](../docs/261_LangGraph原生工具状态与结果存储_2026-11-30.md)。若从 `20261129_03` 以前升级，还需收口历史文档任务及待确认保存。按[升级流程](#升级)停写、备份和显式迁移。旧任务仍需恢复时迁移会拒绝执行。统一工具调用、Planner 回执和后台恢复边界见[260 统一工具调用协议与权限恢复](../docs/260_统一工具调用协议与权限恢复_2026-11-30.md)。

`20261127_04` 提供长期记忆抽取断点和精确事实冲突索引。`MEMORY_CONFLICT_SHADOW_ENABLED` 默认关闭，开启后在关系分析时采集检索候选数量、交集和耗时。详见 [249](../docs/249_长期记忆分片抽取与冲突复核_2026-11-27.md)。

`20261127_03` 标记旧摘要版本质量并清除未完成的旧格式分片草稿。原文和已提交的安全版本保留，后续从已提交边界继续。详见 [248](../docs/248_Chat摘要覆盖与独立回答_2026-11-27.md)。

2026-11-27 的迁移头为 `20261127_04`。从 `20261118_01` 升级会依次应用记忆整理、消息序号唯一约束、待消费的 Chat 记忆触发、消息序号水位、Chat 事件提交通知、摘要质量与事实字段，以及长期记忆分片进度和冲突索引。已有数据先排空 Chat、停写并备份，之后统一恢复 Supervisor 管理的服务。当前实例启用了 `CHAT_SSE_NOTIFY_ENABLED=true`。改为 `false` 后只需重启 `backend` 即回到自适应轮询。部署和验收见 [247](../docs/247_Chat存储与SSE通知上线_2026-11-27.md)。

2026-11-18升级`20261118_01`：停止新请求，待现有 Chat 排空后停止本项目所有写入进程；备份数据库、上传和索引目录，再显式执行升级并重启唯一托管实例。未排空时迁移拒绝执行。旧 Chat v1 图线程和业务恢复快照会被删除，其他任务的业务审计保留；不能用 Alembic downgrade 复原，应使用升级前的完整备份。见[238](../docs/238_LangGraph状态与业务持久化边界审查与整合第一步_2026-11-18.md)。

2026-11-29 起，Supervisor 使用一个 `agent-worker` 执行聊天和存量后台任务。默认有四个聊天并发槽位和一个后台槽位。关闭浏览器后任务继续，主动取消仍使用原接口。`/health/workers` 保留两个检查字段，统一进程的心跳覆盖这两个字段。

从旧版升级时，先按[升级流程](#升级)暂停旧写入者，包括 `chat-worker` 和 `durable-worker`，以仓库外的正式部署备份为迁移前提。执行 `20261129_02` 后，使用 `bash deploy/run_services.sh ctl reread` 和 `ctl update` 加载 `agent-worker`，检查旧角色已移除。`deploy/data_backup.py` 可识别切换前后的写入进程。迁移原子转移调用、产物和检查点线程，包括待执行写入，保留审批 ID。回退需停写并恢复部署前快照，旧应用无法写入新结构。见 [256 聊天执行归并与统一调度](../docs/256_聊天执行归并与统一调度_2026-11-29.md)。

PostgreSQL/pgvector 复用已有服务。Supervisor 同时管理 API、Next.js、知识索引、记忆和摘要 Worker。沙箱 Worker 与本机 Redis 按部署配置启用。

## 安装

在仓库根目录执行，使用 Python 3.11+ 和 Node.js 22.18+（本轮验证 Node 24）：

```bash
python3 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt -r deploy/requirements.txt -c deploy/constraints-py311.txt
backend/.venv/bin/python -m pip check
cd frontend
npm ci
npm run build
```

依据 `backend/.env.example` 创建 `backend/.env`，依据 `frontend/.env.local.example` 创建 `frontend/.env.local`。不要覆盖已有配置。数据库必须先存在并启用 pgvector；使用下方显式Alembic迁移流程，服务启动只校验版本，不自动修改表。

## LangGraph迁移部署（2026-11-06）

同步工具、Chat、Durable、文件审批、文档、记忆提取与知识索引已接入图编排，说明见[迁移与验收](../docs/215_LangGraph迁移完成说明与最终验收_2026-11-06.md)。安装继续使用上面的requirements与Python3.10约束；不能用尚未安装新依赖的旧conda环境启动服务。

- 数据库`20261106_01`新增独立`aiws_graph`原生检查点schema；`20261106_02`按`(step_id,runtime_key)`区分同一步骤的审批图与执行图。运行下面已有的备份/迁移命令，不在Web请求内调用Saver.setup。
- `TOOL_ORCHESTRATION_ENGINE`已退役，遗留环境值不生效。同步链只有图入口，失败后不自动换引擎重做。
- 退役前正式库没有旧AgentRun；缺失/未知`runtime_engine`的导入或旧备份任务会拒绝执行/恢复，需用户重新发起。若部署其他已有旧任务的实例，先清点并安排旧版本处理或让用户重新提交，不能仅改JSON版本号绕过核验。
- Chat工具循环、Durable工具Step、文件和文档审批、文档执行使用原生PG检查点。Chat的最终回答流不续接中断的token。记忆/知识Job仍按原Job租约、游标、generation及Outbox恢复。
- Web 和 Worker 的原生检查点池按部署角色分配，见[数据库连接预算](#数据库连接预算)。用户等待审批期间不持有连接。
- PDF/中文资料导入脚本也改为投递正式解析/索引Job。必须先启动独立knowledge-worker与Redis；等待超时不退回脚本内同步重建索引，任务仍可在Job页追踪。
- 回退应用时保留新迁移链和数据库schema。已产生双角色线程的数据库不能直接恢复旧`step_id`唯一约束；若必须回退数据，应停全部写入者并按备份恢复流程执行，明确备份后的新增数据处理。
- 现有Supervisor仍各保留一个角色；API32007、前端32008、PG35433、Redis36379不变。沙箱仍因Rootless前提不足保持禁用，不向Web授予Docker权限。

首次正式 HTTPS 部署必须配置：

- 后端 `APP_ENV=production`。
- `AUTH_SECRET_KEY` 和 `SECRET_ENCRYPTION_KEY` 使用两个独立的至少 32 字符随机值，不使用示例默认值。凭据加密密钥一旦用于存储数据，不能直接更换，否则旧凭据无法解密；已有开发数据需先规划密钥迁移。
- `CORS_ALLOWED_ORIGINS` 明确填写允许的前端来源，禁止 `*`。
- 前端 `AUTH_COOKIE_SECURE=true`；生产构建运行时默认也是 true。仅本机 HTTP 调试可显式设 false。
- `BACKEND_BASE_URL` 指向实际 API 内网地址。保持服务器凭据共享和私网 MCP 开关默认关闭。

## 启动与停止

2026-11-17增加独立`summary-worker`：数据库持久化分批重建会话摘要，不经Redis，不与长期记忆任务混用。部署前先备份并显式迁移至`20261117_01`，再执行Supervisor的`reread`、`update`加载新角色。每次最多48条并限制输入Token，模型调用期间释放事务；180秒租约、20秒心跳、90秒单次模型期限，每批最多三次瞬态尝试，已提交批次可复用。`GET /api/conversations/{id}/summary-rebuild`查看进度，`POST`显式重试失败任务。摘要无法覆盖且原文超出预算时，Chat 在检索之前通过 SSE 显示状态。失败任务经恢复入口显式重试。Worker停止时取消当前模型等待并重新排队，不续接半截输出。备份脚本及进程巡检均包含本角色。

已有同角色的 Screen 或其他托管实例时，先确认进程身份，再逐个停止旧实例，避免双 Worker 和端口冲突。

```bash
bash deploy/run_services.sh
```

`constraints-py311.txt` 固定本轮 Linux/Python 3.11 验证过的间接依赖。使用其他 Python 或平台需重新验证，而不是假定所有环境等价。

这个命令以前台形式运行 Supervisor；日常查看和控制：

```bash
bash deploy/run_services.sh ctl status
bash deploy/run_services.sh ctl restart backend
bash deploy/run_services.sh ctl stop memory-worker
bash deploy/run_services.sh ctl start memory-worker
backend/.venv/bin/python deploy/check_services.py
```

进程异常退出自动重启，启动连续失败则显示 FATAL，不假装已经正常。日志每个角色最多 5MB × 3 份，Unix 控制 socket 和日志目录限制为当前用户。正常停止时先发送终止信号；Worker 最长等待期限见 `supervisord.conf`，强制退出后仍依赖既有 Lease/幂等恢复，不能保证正在进行的第三方调用撤销。

默认不启动 Redis。若明确是全新单机部署、已有地址没有服务且没有待恢复的 Redis 数据，可设置 `AIWS_MANAGE_REDIS=true`；`AIWS_REDIS_BIN` 指向已安装的 redis-server，默认端口 36379，数据保存在 `.runtime/redis`，启用 AOF。后端 `KNOWLEDGE_REDIS_URL` 必须与之匹配。已有 Redis 部署应保持 false 并复用原地址和持久化目录，不要用空实例覆盖已有队列。

## 数据库连接预算

Supervisor 通过 `AIWS_DB_ROLE` 选择每个进程的默认预算。表中的检查点只计入托管进程实际开启的池。

| 角色 | SQLAlchemy 同步池常驻上限 + 溢出上限 | 图检查点池 | 常规路径合计上限 |
| --- | ---: | ---: | ---: |
| API | 5 + 3 | 0 | 8 |
| Agent Worker | 7 + 4 | 4 | 15 |
| Knowledge Worker | 3 + 1 | 0 | 4 |
| Memory Worker | 2 + 1 | 0 | 3 |
| Summary Worker | 2 + 1 | 0 | 3 |
| Sandbox Worker（启用时） | 2 + 0 | 0 | 2 |

单实例每角色一个进程时，正常业务默认上限合计为 33，开启沙箱后为 35。连接按需打开。开启 `CHAT_SSE_NOTIFY_ENABLED` 后每个 API 进程另计一个监听连接。诊断用 Chat AsyncSession 如果启用，另计每进程 2 个连接且无溢出。独立维护脚本、其他实例、数据库保留连接和共享客户端也需单独计入。启动多个进程时按实际数量乘算。池满时默认等待最多 10 秒。

在 `backend/.env` 中可以用 `POSTGRES_<ROLE>_<KEY>` 修改单个角色，角色名转大写并将连字符改为下划线，例如 `POSTGRES_AGENT_WORKER_GRAPH_POOL_SIZE=4`。通用 `POSTGRES_<KEY>` 次之，最终使用角色默认。可配置项为 `POOL_SIZE`、`MAX_OVERFLOW`、`POOL_TIMEOUT_SECONDS`、`ASYNC_POOL_SIZE`、`GRAPH_POOL_SIZE`。修改后重启对应角色。直接用 Python 启动长期进程时，显式设置 `AIWS_DB_ROLE`。迁移和临时脚本默认 `cli`。

可用以下查询观察活动连接和事务状态，再结合数据库 `max_connections` 和共享负载调参。

```sql
SELECT application_name, state, count(*)
FROM pg_stat_activity
WHERE application_name LIKE 'aiws-%'
GROUP BY application_name, state
ORDER BY application_name, state;
```

## 主机重启后的恢复

2026-11-29，本机通过用户级 `aiws-postgres.service` 托管原 PostgreSQL 18 数据目录，仍监听 `127.0.0.1:35433`。`aiws.service` 依赖该数据库单元，再由 Supervisor 启动 API、前端、Worker 和复用原 AOF 目录的 Redis。两个单元已启用，用户 linger 已启用。单元文件在 `/home/ligengnan/.config/systemd/user/`，避免系统在 `/disk2` 尚未就绪时无法读取服务定义。旧 Supervisor 实例曾以 Bubblewrap 模式手动启动 `sandbox-worker`。升级后沿用同一角色名并按 [沙箱部署手册](SANDBOX.md) 接入 OpenSandbox。

日常用 `systemctl --user status aiws-postgres.service aiws.service` 查看两个单元，用 `bash deploy/run_services.sh ctl status` 查看各角色。服务恢复后运行 `deploy/check_services.py` 检查 API、前端转发和后台心跳。

Screen 本身不负责主机重启恢复。正式运行可将 `aiws.service.example` 复制为 `~/.config/systemd/user/aiws.service`，修改其中仓库路径和 Node.js 所在 PATH，再执行：

```bash
systemctl --user daemon-reload
systemctl --user enable --now aiws.service
systemctl --user status aiws.service
```

不要同时再启动一套 Screen。需要退出登录后仍运行时，由管理员确认该用户的 linger 策略。外部 PostgreSQL/Redis 也需要各自的服务托管。此处提供的是单机进程恢复方案，不代表高可用或已配置外部告警。

如果当前终端的 HOME 与用户 systemd 管理器使用的 HOME 不同，复制文件后需先运行 `systemctl --user link /绝对路径/aiws.service` 再 reload/enable；不要为了修复路径问题修改 HOME。

## 健康状态怎么判断

- `GET /health`、`GET /health/live`：仅判断 API 进程可以响应；返回 200 不代表数据库和队列可用。
- `GET /health/ready`：并发执行 PostgreSQL `SELECT 1` 和 Redis `PING`，单项有网络/查询等待上限；全部正常返回 200，否则 503。结果不暴露内部地址、密码或异常正文。
- `GET /health/workers`：检查聊天及后台任务调度器心跳，至少一个 `idle/running` 实例在 90 秒内报活返回 200，缺失、全部停止/过期或数据库查询失败返回 503；即使没有待执行任务也检查。只返回状态与检查耗时，不公开 Worker 标识、任务或连接信息。异常强杀可能在旧心跳超过 90 秒后才被识别，不能承诺瞬时发现。
- `deploy/check_services.py`：再加上 `/health/workers`、前端页面、Next.js `/api/health/ready` 到后端的真实转发链路，以及六个应用进程 RUNNING 状态；全部正常退出码 0，否则 1。可接外部定时监控，但当前未实现通知渠道。
- Web ready 与后台能力分开：Worker 故障不使仍可用的普通 Chat 被摘流。知识库/记忆 Worker 目前只覆盖受管进程状态；Durable 的陈旧 Worker、排队/租约告警继续查看运行面板。近期有心跳不证明工具凭据有效或端到端任务成功，探针不执行收费模型或外部工具请求。

建议就绪检查间隔 15—30 秒，不在每个业务请求前额外调用，也不调用收费模型 API 作为健康探针。

## 公网入口边界

本仓库默认只监听回环地址。正式对外服务需配置可信 HTTPS 反向代理、限制请求体大小，并关闭流式响应缓冲；TLS 证书、域名、防火墙和外部告警必须按实际部署验证。本轮本机验收不代表已经公开上线。
# 第二批数据与迁移操作

## 升级

先在停写窗口执行成套备份，然后使用显式迁移命令。应用启动只检查版本，不会自行 `ALTER TABLE`：

```bash
PYTHONPATH=backend backend/.venv/bin/python deploy/data_backup.py backup /path/to/backup --pg-bin /path/to/pg-bin
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database upgrade --backup-dir /path/to/backup
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database check
```

已有业务表时，升级命令校验当前数据库的备份清单。尚未受 Alembic 管理的历史库额外使用 `--adopt-legacy`，并验证表、列和索引。备份命令会恢复进入备份时的托管状态，执行迁移前确认写入者均已暂停。迁移失败时版本号随事务回滚。若 `20261126_01` 检测到重复的非空消息序号，应在停写窗口人工核对受影响会话及摘要、记忆游标。历史空序号可以保留。

## 恢复演练

恢复只能写入新建的隔离数据库和两个不存在的目录，不能覆盖正在运行的数据目录：

```bash
PYTHONPATH=backend backend/.venv/bin/python deploy/data_backup.py restore /path/to/backup \
  --pg-bin /path/to/pg-bin --target-db aiws_restore_test \
  --uploads /srv/aiws-restore/uploads --indexes /srv/aiws-restore/indexes
```

恢复后再对隔离库运行迁移并执行用户、知识库 Chunk、上传文件和索引文件查询。备份不包含 `.env` 或解密密钥，恢复服务必须注入原 `SECRET_ENCRYPTION_KEY`。

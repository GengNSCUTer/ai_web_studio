# 单机部署与运行检查

以下命令从仓库根目录执行。首次部署按顺序准备环境、初始化空库、启动和检查。已有数据先读[升级](#升级)，避免在运行目录直接替换依赖或前端构建。另见[系统架构](../docs/architecture.md)和[沙箱手册](SANDBOX.md)。

## 安装与配置

使用 Linux、Python 3.11 和 Node.js 22.18+。参考 [后端示例](../backend/.env.example) 和 [前端示例](../frontend/.env.local.example) 分别配置 `backend/.env`、`frontend/.env.local`，保留已有值。先准备 PostgreSQL/pgvector 和 Redis，核对 `POSTGRES_*`、`KNOWLEDGE_REDIS_URL`、`UPLOAD_DIR` 和 `KNOWLEDGE_INDEX_DIR`。跨进程使用一致的绝对数据目录。

```bash
python3.11 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt -r deploy/requirements.txt -c deploy/constraints-py311.txt
backend/.venv/bin/python -m pip check
(cd frontend && npm ci && npm run build)
```

正式环境设置 `APP_ENV=production`，`AUTH_SECRET_KEY` 和 `SECRET_ENCRYPTION_KEY` 分别使用至少 32 字符的独立随机值。直接替换加密密钥会使旧凭据无法解密。明确列出 `CORS_ALLOWED_ORIGINS`，禁用通配符。设置 `BACKEND_BASE_URL` 为 API 内网地址、`AUTH_COOKIE_SECURE=true`。对外使用可信 HTTPS 反向代理，限制请求体大小并关闭 SSE 缓冲。凭据共享和私网 MCP 默认保持关闭。

仅新建空库可直接初始化，应用启动只检查版本。

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database upgrade
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database check
```

## 启动与检查

[启动脚本](run_services.sh) 前台运行 Supervisor。先排除重复实例，再执行 `bash deploy/run_services.sh`。使用 systemd 时由单元启动。`AIWS_MANAGE_REDIS` 和 `AIWS_MANAGE_SANDBOX` 默认均为 `false`，需在启动 Supervisor 的环境设置。仅新建本机 Redis 时启用前者，确认 `AIWS_REDIS_BIN`、`AIWS_REDIS_PORT`（默认 36379）和后端 URL 一致。AOF 位于 `$AIWS_RUN_DIR/redis`，已有部署保留原数据与队列。

另开终端，沿用相同运行目录和端口配置。

```bash
bash deploy/run_services.sh ctl status
bash deploy/run_services.sh ctl tail -f agent-worker
```

退出日志跟随后运行 `backend/.venv/bin/python deploy/check_services.py`。默认检查 API `127.0.0.1:32007` 和前端 `127.0.0.1:32008`，可用 `--backend`、`--frontend` 传入完整基础 URL。全部通过退出 0，失败退出 1。

- `/health/live` 仅表示 API 可响应。`/health/ready` 检查 PostgreSQL 与知识库 Redis。巡检还访问前端首页和 `/api/health/ready`，验证转发。
- `/health/runtime` 返回进程导入时的代码版本、磁盘上的迁移头、实际库版本、旧执行开关及沙箱和个人助手心跳。部署包没有 Git 元数据时，可用 `AIWS_CODE_VERSION` 指定提交 ID。未提交的源码变更不会体现在提交 ID 中。检查响应中的版本和状态，不能仅凭 HTTP 200 判断可用。
- `/health/workers` 检查 `chat_worker` 和 `durable_worker` 两项心跳，统一由 `agent-worker` 覆盖。异常退出后旧心跳最多可保留 90 秒。就绪或心跳检查失败返回 503。
- [巡检脚本](check_services.py) 要求 `backend`、`frontend`、`agent-worker`、`knowledge-worker`、`memory-worker`、`summary-worker` 均为 RUNNING。知识索引、记忆和摘要只检查进程状态。可选 Redis 和沙箱需另查，探针不调用模型或工具。

用 `bash deploy/run_services.sh ctl restart backend` 重启单个角色，也可按需将 `restart` 换成 `stop` 或 `start`。出现 FATAL 时查 `AIWS_RUN_DIR`（默认 `.runtime`）下的 `supervisor.log` 和角色日志。强杀 Worker 无法保证撤销已发出的第三方调用。

## 升级

当前迁移头为 `20261224_06`。先核对旧库版本、旧应用与配置，保留可恢复的旧发布包。检查跨越的[迁移脚本](../backend/migrations/versions/)，安排停写窗口。

- `20261118_01` 清理旧聊天快照。`20261126_01` 遇到重复非空消息序号会阻断升级，先核对会话、摘要和记忆游标。
- `20261129_02` 起迁移聊天归属和检查点。后续迁移拒绝未收口的旧任务或审批。`20261130_03` 至 `_05` 转移结果并移除旧产物、步骤表。旧应用无法直接复用新状态。
- `20261203_03` 校验并转存旧沙箱副本，仍有旧命令运行会拒绝迁移。`20261208_01` 合并工具权限、更新审核快照和提交配额。迁移时必须能访问原上传目录。
- `20261222_01` 新增个人助手的任务、运行、授权、收件箱、事件和心跳表。启用前请读[个人助手指南](../docs/assistant.md)。已有助手实例应先停用飞书入口、暂停调度，待执行和外发收口后停止 `personal-agent-worker` 和 `openclaw-gateway`。另行保护 Gateway 的配置、私有会话和模型凭据，数据库备份不包含这些文件。
- `20261224_01` 增加个人线程到普通会话的映射、线程索引和消息来源标记。升级只扩展结构，续聊由本人按需发起。回退导航时用[前端开关](../frontend/README.md#验证统一入口与回退)，保留新版后端和映射。已有导入记录时，降级删列会丢失来源边界，可能触发重复导入或误提取记忆。
- `20261224_02` 和 `20261224_03` 分别扩展聊天运行和计划归属。存量计划默认继续由原调度器负责。先停写并升级数据库，再使用同一版本的 API 与 Worker。回退前先暂停新计划，核对在途运行、最近触发和实际回执。存在新计划或活动的后台运行时，相应降级会被拒绝。保留扩展字段，避免两个调度器处理同一计划。
- `20261224_04` 增加工作区公开检索开关、计划公开主题和限定授权信息。存量工作区默认关闭公开检索。新版[聊天工具运行时](../backend/app/services/chat_tool_runtime.py)采用 v8。停写前尽量等待旧版工具执行、审批和排队恢复结束。无法兼容的已启动运行会标记为中断，重新发起前先对账已有回执和实际文件。升级后按项目核对需要联网的任务及[公开资料范围](../docs/tools.md#工作区公开检索)。回退前暂停依赖新版交付或联网的计划，保留新字段及已消耗次数。存在依赖这些字段的计划或授权时降级会被拒绝。
- `20261224_05` 增加个人计划交接记录。升级本身不会切换调度归属。需要移交时在恢复服务之前执行[移交与回退](#移交旧计划与回退)。
- `20261224_06` 增加只读子任务及其父运行的累计请求和工具计数。迁移不会启用[并行分析](../docs/chat.md#什么时候使用并行分析)。仅在需要试用时，在 API 和 Agent Worker 同时配置 `AIWS_PARALLEL_ANALYSIS=1`，并核对 `AIWS_PERSONAL_USER_ID`。回退时先关闭开关，核对等待中的主任务和已提交的调用。已有启用记录时禁止删除计数和子任务表。

**停写。** 暂停新请求，让旧 Worker 排空聊天、后台工具、文档保存和沙箱任务，处理待审批项。记录 `ctl status`，保持 Supervisor 控制端可用。先手动停止已启用的 `sandbox-worker`、其他实例和独立写入脚本。旧部署按实际状态停止 `chat-worker`、`durable-worker`。当前六个必需角色可这样暂停。

```bash
bash deploy/run_services.sh ctl stop frontend backend agent-worker knowledge-worker memory-worker summary-worker
bash deploy/run_services.sh ctl status
```

**备份。** 升级期间使用本版本[备份脚本](data_backup.py)的 `--require-stopped`。它在备份前、写入完成标记前分别检查 Supervisor 中的前端、API、Worker 和旧网关，全程不启停角色。两次检查之间仍需维持停写，单独核对托管范围外的写入者。省略该参数时沿用日常备份行为，可能在退出时恢复原来运行的写入进程，且不会自动暂停沙箱。

旧发布包没有该选项时，从候选发布目录执行新版脚本，明确沿用原 `AIWS_RUN_DIR`、`AIWS_PYTHON`、数据库配置和两个绝对数据路径。先确认 `ctl status` 指向原实例。下例将 `BACKUP` 设为仓库和数据目录外尚不存在的私有路径，`PG_BIN` 指向匹配的 PostgreSQL 客户端目录。保留变量供后续步骤使用。

```bash
BACKUP="$HOME/aiws-backups/$(date +%Y%m%d-%H%M%S)"
PG_BIN="$(pg_config --bindir)"
backend/.venv/bin/python deploy/data_backup.py backup "$BACKUP" --pg-bin "$PG_BIN" --require-stopped
bash deploy/run_services.sh ctl status
```

**迁移。** 核对 `database.dump`、`uploads.tar.gz`、`indexes.tar.gz` 和 `manifest.json`，确认仍停写。切换新版代码，按安装步骤更新依赖并构建。已有业务表必须提供同库完整备份。仅未纳入 Alembic 的历史库在核对表、列和索引后追加 `--adopt-legacy`。任一步失败即停止，保留备份并排查。

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database upgrade --backup-dir "$BACKUP"
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database check
```

**恢复运行。** 版本检查通过后，先完成需要的[计划移交](#移交旧计划与回退)。首次引入 `AIWS_PERSONAL_AUTOSTART` 或变更 `AIWS_LEGACY_EXECUTION` 时，通过原托管单元重启 Supervisor，旧父进程不会重新加载启动器中的环境变量。仅更新配置且启动环境不变时，原 Supervisor 用 `bash deploy/run_services.sh ctl reread` 和 `bash deploy/run_services.sh ctl update` 加载配置。`update` 可能自动启动变更角色。查 `ctl status`，只对仍停止且需要的角色执行 `ctl start 角色名`。确认本次要求停用的旧角色已停止，完成[巡检](#启动与检查)和业务抽查后再开放流量。

## 移交旧计划与回退

在匹配当前版本的隔离恢复库先演练。正式操作另行安排停写窗口，完成上面的备份、迁移和版本检查。停止旧入口接收请求，核对所有在途运行、待批操作、沙箱作业及未确认的外发。移交期间停止新旧两边的领取。禁止在有工作区计划的数据库上启动无法区分调度归属的旧二进制版本。

以下命令在仓库的 `backend` 目录执行。在当前终端将 `AIWS_PERSONAL_USER_ID` 设置为后端绑定的本人账号 ID，核对解释器和目标库。先用[只读盘点](../backend/scripts/workspace_handoff.py)逐项核对历史、计划、下次触发、授权剩余次数和成果引用。只将输出保存在受保护的运维目录。

```bash
.venv/bin/python -m scripts.workspace_handoff --user-id "$AIWS_PERSONAL_USER_ID"
```

核对指定任务后，在同一命令后追加 `--task-id "$TASK_ID" --apply` 移交。`--apply` 和 `--rollback` 省略 `--task-id` 时会处理该账号的全部符合条件的计划。再次执行盘点，核对计划归属和下次触发时间。重复移交不应新增业务记录。无法等价迁移的旧计划保留原归属。授权、未确认通知或在途操作须由本人逐项核对，不自动批准、不向新路径重放。

所有依赖旧角色的业务均已收口后，保留本人绑定，将 Supervisor 启动环境和后端环境都设为 `AIWS_LEGACY_EXECUTION=0`。只改 `backend/.env` 无法改变 Supervisor 的启动环境。按[升级](#升级)重启原托管单元使新环境生效。启动器此时忽略原有的 `personal-autostart.ini`，恢复开关时会沿用旧偏好。若还要持久关闭自启，记录原值后在仓库根目录执行 `bash deploy/run_services.sh personal-autostart false`。只修改自启文件不会停止已运行的进程。核对旧角色已停，检查运行版本、数据库版本、Agent Worker 心跳以及本人账号的旧历史链接、审批和附件实读。

从新版仓库根目录执行切换巡检。`EXPECTED_CODE` 应取本次核准的发布版本，下面假设该目录为干净的目标提交。若部署设置了 `AIWS_CODE_VERSION`，使用发布记录中的相同值。

```bash
EXPECTED_CODE="$(git rev-parse --short=12 HEAD)"
backend/.venv/bin/python deploy/check_services.py \
  --expect-code "$EXPECTED_CODE" --expect-schema 20261224_06 --expect-legacy-disabled
```

巡检同时核对新代码、迁移头、库版本、API 关闭旧执行、个人 Worker 心跳状态和两个旧进程。本人账号仍需登录验证绑定和旧历史访问，另查沙箱状态。保留切换前后的计划归属、下一次触发时间和已领取记录，经过至少一个实际计划周期，逐一核对运行、待审批、外发回执、授权消耗及交付文件。确认没有旧执行依赖或未决结果后，再单独清理旧角色。

回退调度归属前再次停写并核对新运行、已触发时间、外部动作及落盘修订。先用 `--task-id "$TASK_ID" --rollback` 代替移交参数，再次只读对账。若提示阻塞，保留原状态并调查。在两个环境恢复 `AIWS_LEGACY_EXECUTION=1` 后，只启动能识别两种归属的版本。按原记录恢复自启设置。保留已生成的记录与会话。若确需恢复整库，按下节核对恢复点，单独处理备份之后的数据及已发生的外部操作。

## 恢复演练与回退

预建同一 PostgreSQL 实例上的独立空库，指定两个不存在、互不重叠且与源数据和备份隔离的目录。沿用上面的备份变量。

```bash
backend/.venv/bin/python deploy/data_backup.py restore "$BACKUP" \
  --pg-bin "$PG_BIN" --target-db aiws_restore_test \
  --uploads "$HOME/aiws-restore/uploads" --indexes "$HOME/aiws-restore/indexes"
```

在隔离环境将数据库、两个目录和 Redis 指向演练资源，注入原 `SECRET_ENCRYPTION_KEY`，使用匹配版本检查用户、知识分块、上传文件、索引和沙箱版本。备份不含环境文件、密钥或 Redis 数据。演练升级时需为恢复库重新制作同名库备份。正式回退须再次停写，先处理备份后的新增数据，再切回匹配的旧发布包和同一恢复点的数据。破坏性迁移不能靠 `downgrade` 复原。

## 数据库连接预算

Supervisor 通过 `AIWS_DB_ROLE` 选择每个进程的默认预算。[池配置](../backend/app/core/database_pool.py) 为 API 预设 2 个图连接，Agent Worker 为 4，其余 Worker 各 1。当前仅 `scripts.run_agent_worker` 在入口开启常驻检查点池。表中只计常规路径实际启用的池，连接按需建立。

| 角色 | SQLAlchemy 同步池常驻上限 + 溢出上限 | 图检查点池 | 常规路径合计上限 |
| --- | ---: | ---: | ---: |
| API | 5 + 3 | 0 | 8 |
| Agent Worker | 7 + 4 | 4 | 15 |
| Knowledge Worker | 3 + 1 | 0 | 4 |
| Memory Worker | 2 + 1 | 0 | 3 |
| Summary Worker | 2 + 1 | 0 | 3 |
| Sandbox Worker（启用时） | 2 + 0 | 0 | 2 |
| Personal Agent Worker（启用时） | 2 + 1 | 0 | 3 |

单实例每角色一个进程时，正常业务默认上限合计为 33，开启沙箱后为 35，同时启用个人助手后为 38。OpenClaw Gateway 不直接连接业务库。连接按需打开。开启 `CHAT_SSE_NOTIFY_ENABLED` 后每个 API 进程另计一个监听连接。诊断用 Chat AsyncSession 如果启用，另计每进程 2 个连接且无溢出。独立维护脚本、其他实例、数据库保留连接和共享客户端也需单独计入。启动多个进程时按实际数量乘算。池满时默认等待最多 10 秒。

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

参考 [systemd 用户单元](aiws.service.example) 配置 `~/.config/systemd/user/aiws.service`，核对工作目录、启动路径、Node.js PATH 和可选角色环境变量。另行托管 PostgreSQL 和外部 Redis，确认挂载及依赖就绪。退出登录后仍需运行时检查用户 linger 策略。先停旧的手工实例，再启用单元。

```bash
systemctl --user daemon-reload
systemctl --user enable --now aiws.service
systemctl --user status aiws.service
```

重启后按[启动与检查](#启动与检查)确认进程、依赖和转发链路。若用户管理器与终端的 HOME 不同，先用 `systemctl --user link` 指向实际单元的绝对路径。

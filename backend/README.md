# 后端开发

从仓库根目录运行以下命令。FastAPI 入口在 `backend/app/main.py`，路由在 `backend/app/api/routes/`，业务逻辑在 `backend/app/services/`。参阅[文档导航](../docs/README.md)和[系统架构](../docs/architecture.md)。

## 准备开发库

下面的创建命令适用于新环境。已有虚拟环境先检查 `backend/.venv/bin/python --version`。若版本不匹配，请另建 Python 3.11 环境并替换示例中的解释器路径。启动脚本可用 `AIWS_PYTHON` 指定解释器绝对路径。

```bash
python3.11 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt -r deploy/requirements.txt -c deploy/constraints-py311.txt
backend/.venv/bin/python -m pip check
test -e backend/.env || cp backend/.env.example backend/.env
```

按 [配置示例](.env.example) 编辑 `backend/.env`。先创建独立的 PostgreSQL 开发库并启用 pgvector，核对 `POSTGRES_*`（示例端口 35433）和 `KNOWLEDGE_REDIS_URL`（示例端口 36379）。`memory-worker` 从 PostgreSQL 领取任务。`MEMORY_REDIS_URL` 用于记忆读取缓存，未设置时沿用 `KNOWLEDGE_REDIS_URL`。将 `CORS_ALLOWED_ORIGINS` 对准前端来源，为 `AUTH_SECRET_KEY` 和 `SECRET_ENCRYPTION_KEY` 分别生成至少 32 字符的随机值。已有数据保留原加密密钥。

仅首次初始化空库时执行第一行。已有库先按[升级流程](../deploy/README.md#升级)备份迁移。服务启动只校验版本。

```bash
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database upgrade
PYTHONPATH=backend backend/.venv/bin/python -m scripts.migrate_database check
```

## 联调聊天

每行各开一个终端。已由 Supervisor 托管的角色无需重复启动。

```bash
bash backend/scripts/run_dev.sh
(cd backend && AIWS_DB_ROLE=agent-worker .venv/bin/python -m scripts.run_agent_worker)
```

API 默认监听 `127.0.0.1:32007`，由 `APP_HOST`、`APP_PORT` 控制。脚本未启用热重载，修改后重启相关进程。在[前端](../frontend/README.md)设置页确认模型、地址与凭据。本地 Ollama 默认地址由 `OLLAMA_BASE_URL` 指定。

- API 无响应先查 `/health/live`，依赖异常看 `/health/ready` 返回的 PostgreSQL、Redis 分项。
- [聊天](../docs/chat.md)一直排队时查 `/health/workers` 和 `agent-worker` 输出。断开 SSE 后任务仍可继续，停止生成需显式取消。
- [知识索引](../docs/knowledge.md)、[记忆提取](../docs/memory.md)和摘要重建需各自的 Worker。完整启动和[数据库连接预算](../deploy/README.md#数据库连接预算)见[部署手册](../deploy/README.md)，审批与文件写回见[工具说明](../docs/tools.md)。

## 定向检查

```bash
PYTHONPATH=backend backend/.venv/bin/python -m unittest backend.tests.test_health backend.tests.test_chat_runs
```

运行真实模型或数据库用例前先检查目标库、凭据和调用成本，见[测试与评测](../docs/evaluation.md)。

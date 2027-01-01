"""本机发布的只读检查。仅返回运行提交、迁移版本或在途数量。"""

from pathlib import Path
import re
import sys

import httpx
from sqlalchemy import create_engine, text

TABLES = ("agent_runs", "agent_approvals", "sandbox_jobs", "knowledge_jobs",
          "conversation_summary_jobs", "memory_extraction_jobs", "memory_maintenance_jobs",
          "personal_runs", "chat_runs")


def idle(connection):
    connection.execute(text("SET TRANSACTION READ ONLY"))
    for table in TABLES:
        count = connection.scalar(text(f"""SELECT count(*) FROM {table} WHERE status IN
            ('pending','queued','running','processing','awaiting_approval','waiting_approval',
             'waiting_tool','cancel_requested','approval','tool','cancelling','executing')"""))
        if count:
            raise SystemExit(f"{table} 在途数量 {count}，请先排空")


def runtime(client, build):
    payload = client.get("http://127.0.0.1:32007/health/runtime").raise_for_status().json()
    if not re.fullmatch("[0-9a-f]{12}", payload.get("code_version") or ""):
        raise SystemExit("无法确认真实运行提交")
    if payload.get("sandbox_worker") != "ready":
        raise SystemExit("沙箱心跳异常")
    home = client.get("http://127.0.0.1:32008/").raise_for_status()
    if not build or build not in home.text:
        raise SystemExit("前端运行构建与磁盘不符")
    return payload


def main(phase):
    from app.core.config import settings
    from alembic.script import ScriptDirectory
    from app.core.migrations import migration_config

    engine = create_engine(settings.sqlalchemy_database_uri)
    if engine.url.host != "127.0.0.1" or engine.url.port != 35433:
        raise SystemExit("数据库地址不符合本机部署")
    if not all(Path(path).is_absolute() and Path(path).is_dir()
               for path in (settings.upload_dir, settings.knowledge_index_dir)):
        raise SystemExit("备份数据路径不存在或不是绝对路径")
    if phase == "after":
        with httpx.Client(trust_env=False) as client:
            runtime(client, Path("frontend/.next/BUILD_ID").read_text().strip())
        print(ScriptDirectory.from_config(migration_config()).get_current_head())
        return
    with engine.connect() as connection:
        idle(connection)
        if phase == "before":
            with httpx.Client(trust_env=False) as client:
                payload = runtime(client, Path("frontend/.next/BUILD_ID").read_text().strip())
            revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
            if not revision or revision != payload.get("database_version"):
                raise SystemExit("数据库版本与运行实例不符")
            print(payload["code_version"])


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        sys.exit(f"无法核实本机发布条件，错误类型 {type(exc).__name__}")
